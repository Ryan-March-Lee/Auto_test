"""步骤 10 收尾：真实 MainWindow + ApplicationCoordinator 的离屏流程回归。

这些用例不使用协调器替身：它们构造真实窗口、真实 TestConfigurationPage 和真实运行契约，
固定“页面信号 → 协调器 → 运行目录 / 状态栏”的端到端接线，避免只靠属性写入的
静态门禁来判断所有权。
"""

import copy
import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from application.dto import (
    AmplifierFrequencyResult,
    AmplifierMeasurementResult,
)
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import LoadedResultDto
from domain.run.models import RunStatus
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.configuration_snapshot_repository import (
    FileConfigurationSnapshotRepository,
)
from infrastructure.persistence.run_repository import RunRepository
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.measurement_console_model import CheckState
from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_stage import StageState
from presentation.qt.measurement_state import (
    MeasurementKind,
    MeasurementResultReference,
    MeasurementStatus,
    MeasurementViewState,
)
from presentation.qt.theme import MOTION_COMPLETE_MS
from tests.support.gui_contract_doubles import (
    ConnectedPort as _ConnectedPort,
    RecordingConnectionWorker as _RecordingConnectionWorker,
    fully_valid_gui_config as _fully_valid_gui_config,
)
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import (
    click_stage,
    completion_running,
    pulse_running,
    stage_button,
    wait_for_quick,
)
from tests.ui.test_gui_import import gui_dependencies_available


_APPLICATION = None
RUN_ID = "20261028T010203Z_abcdef12"
RESULT_ID = f"run::{RUN_ID}::results/amplifier_measurement.json"
REPORT_LOCATION = f"/runs/{RUN_ID}/artifacts/amplifier_report.html"


class _StaticReportLocation:
    """报告定位端口替身：按需返回固定状态，并记录被查询的结果标识。"""

    def __init__(self, report):
        self.report = report
        self.result_ids = []

    def report_for_result(self, result_id):
        self.result_ids.append(result_id)
        return self.report


def _measurement_state(kind: MeasurementKind, status: MeasurementStatus):
    """构造 controller 真正会发出的状态快照，供真实窗口的信号接线使用。"""
    base = MeasurementViewState(kind)
    if status is MeasurementStatus.PREPARING:
        view = base.prepare()
    elif status is MeasurementStatus.RUNNING:
        view = base.prepare().run()
    elif status is MeasurementStatus.WAITING_FOR_CONTINUE:
        view = base.prepare().run().wait_for_continue("等待继续")
    elif status is MeasurementStatus.STOPPING:
        view = base.prepare().run().stop("用户停止", stopping=True)
    elif status is MeasurementStatus.COMPLETED:
        view = base.prepare().run().finish(
            MeasurementResultReference("result-id", kind, {"value": 1})
        )
    elif status is MeasurementStatus.FAILED:
        view = base.prepare().run().fail("测量失败")
    elif status is MeasurementStatus.CANCELLED:
        view = base.prepare().run().stop("用户停止")
    elif status is MeasurementStatus.EMERGENCY_STOPPED:
        view = MeasurementViewState(
            kind,
            status=MeasurementStatus.EMERGENCY_STOPPED,
            stop_reason="急停",
        )
    else:
        raise AssertionError(f"未覆盖的状态: {status}")
    return ControllerState(kind, status, view)


def _loaded_amplifier_result() -> LoadedResultDto:
    return LoadedResultDto(
        RESULT_ID,
        "amplifier_measurement.json",
        AmplifierMeasurementResult(
            run_id=RUN_ID,
            frequencies=(
                AmplifierFrequencyResult(
                    frequency_ghz="4.8",
                    sweep_data={
                        "input_power_dut": [-20.0],
                        "output_power_dut": [-9.0],
                    },
                ),
            ),
        ),
    )


class _UnconfirmedClosePort:
    """关闭返回逐项错误的端口替身（模拟 RF 未确认关闭）。"""

    def close_all(self, *, close_rf=False):
        return [RuntimeError("RF 未确认关闭")]


def _shared_application():
    """整个模块共用一个 QApplication。

    重建应用会再次 ``setStyleSheet``，而 Qt 会给当时存活的每个控件重新 polish；
    多个测试类各建一次应用时，第二类要为上一类留下的窗口付出整段重样式开销。
    """
    global _APPLICATION
    if _APPLICATION is not None:
        return _APPLICATION
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        from presentation.qt.main_window import build_application

        app = build_application([])
    _APPLICATION = app
    return app


def _destroy_window(window) -> None:
    """关闭并销毁窗口，别把上百个控件留在应用里。

    ``close()`` 只隐藏窗口：C++ 对象仍在 ``QApplication.allWidgets()`` 里，之后每次
    全应用 ``setStyleSheet`` / ``processEvents`` 都要为它付代价。用例之间累积几百个
    这样的窗口时，同一个离屏用例会从毫秒级涨到秒级。

    销毁后立刻收一次循环垃圾。窗口、页面和协调器之间的信号连接（Qt 槽保存绑定方法）
    构成 Python 引用环，不显式回收就要等解释器在某个分配点做分代回收；若那一次回收
    恰好落在 ``processEvents`` 里，Qt 正在遍历控件时销毁整棵窗口/页面树，就是一次
    ``0xC0000005``。在用例边界回收，Qt 不在调用栈上，销毁顺序是安全的。
    """
    from tests.support.qt_cleanup import destroy_widgets

    destroy_widgets(window)
    gc.collect()


@unittest.skipUnless(gui_dependencies_available(), "当前环境缺少完整 GUI 依赖")
class MainWindowCoordinatorFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = _shared_application()

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.paths = PathService(self.root)
        self.config_path = self.paths.config_file
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config()), encoding="utf-8"
        )

    def _silence_dialogs(self):
        """离屏环境里任何模态对话框都会永久阻塞，这里统一替身并记录调用。"""
        from PySide6.QtWidgets import QMessageBox

        dialogs = {}
        for name in ("critical", "warning", "information"):
            patcher = patch(f"presentation.qt.main_window.QMessageBox.{name}")
            dialogs[name] = patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch(
            "presentation.qt.main_window.QMessageBox.question",
            return_value=QMessageBox.Yes,
        )
        dialogs["question"] = patcher.start()
        self.addCleanup(patcher.stop)
        # 命名配置的对话框在独立的窗口动作模块里：名称输入在那里弹出；QMessageBox 是
        # 同一个类对象，上面的补丁已经同时覆盖该模块，不能再重复 patch 同一属性。
        patcher = patch(
            "presentation.qt.configuration_snapshot_actions.QInputDialog.getText",
            return_value=("集成测试配置", True),
        )
        dialogs["input"] = patcher.start()
        self.addCleanup(patcher.stop)
        return dialogs

    def _window(self):
        from presentation.qt.main_window import MainWindow

        # 构造窗口本身不应弹窗；构造后再安装对话框替身，保证失败路径可断言。
        window = MainWindow(paths=self.paths, quick_configuration_wizard=False)
        self.addCleanup(_destroy_window, window)
        return window

    def _release_test_ports(self, coordinator):
        """用例结束后的模拟现场确认：只修改测试端口，不绕过生产清理入口。"""
        for port in tuple(coordinator._unreleased_ports):
            port.close_all = lambda *, close_rf=False: []
        if coordinator.has_unreleased_ports():
            self.assertTrue(coordinator.retry_unreleased_ports())

    def _release_started_pending_run(self, coordinator, prepared):
        """模拟人工确认已开始运行保留；仅释放测试中的待提交引用。"""
        self.assertTrue(prepared.run_directory.is_dir())
        coordinator._pending_run = None
        coordinator._pending_run_created_here = False
        coordinator._set_state(RunFlowState.CONFIGURING)

    def _scan_and_select(self, window):
        """在仪表配置页完成一次确定性的模拟查找，并勾选一台设备。

        窗口默认的扫描器会读临时目录里的设备表；这里换成集成测试使用的模拟设备表，
        使“查找 → 勾选 → 下一步”的整条页面流程可以离屏复现，不依赖现场网络。
        """
        from tests.integration.device_discovery.support import scanner_factory

        page = window.connection_page
        panel = page.discovery_panel
        panel.scanner_factory = scanner_factory
        panel.request_scan()
        self.assertIsNotNone(panel.worker)
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.assertIsNone(panel.worker)
        panel.wait_stack.finish_cycle()
        self.app.processEvents()
        self.app.processEvents()
        if panel.deal_animation.is_running():
            panel.deal_animation.finish()
            self.app.processEvents()
        for card in panel.cards():
            if card.is_checked():
                panel.set_card_checked(card.data.heading, False)
        heading = next(
            card.data.heading
            for card in panel.cards()
            if card.checkable and card.data.role == "信号发生器"
        )
        panel.set_card_checked(heading, True)
        self.app.processEvents()
        return panel

    def _finalize_with_fake_worker(self, window):
        """走真实最终化事务，只把连接 worker 换成不打开设备的替身。"""
        prepared = SimpleNamespace(
            run_id="20261104T010000Z_final001",
            run_directory=self.root / "runs" / "20261104T010000Z_final001",
            run_repository=RunRepository(paths=self.paths),
            hardware_connection_path=lambda: self.root / "frozen-hardware.json",
        )
        window.coordinator._instrument_worker_factory = _RecordingConnectionWorker
        with patch(
            "app.gui_runtime.prepare_configuration",
            return_value=prepared,
        ):
            window._finalize_run()
        return prepared

    def _prepare_and_commit(self, window):
        """走真实事务步骤冻结并提交运行（用替身端口代替硬件连接）。"""
        prepared = window.coordinator.prepare_pending_run()
        self.assertIsNotNone(prepared)
        self.assertTrue(window.coordinator.commit_finalization(_ConnectedPort()))
        return prepared

    def test_window_exposes_the_coordinator_state_and_initial_run_status(self):
        self._silence_dialogs()
        window = self._window()

        self.assertIs(window.coordinator.gui_data_service, window.gui_data_service)
        self.assertIs(window.coordinator.controller, window.measurement_controller)
        self.assertIs(window.config, window.coordinator.config)
        self.assertIsNone(window.prepared_run)
        self.assertEqual(
            window.test_config_page.run_status_label.text(), "当前执行: 未连接"
        )

    def test_save_does_not_create_a_run_directory_or_connect(self):
        """保存只写命名配置快照：执行上下文留到“连接仪器”时再冻结。"""
        self._silence_dialogs()
        window = self._window()
        repository = RunRepository(paths=self.paths)
        runs_root = repository.root

        window.save_config()

        self.assertFalse(
            runs_root.exists() and any(runs_root.iterdir()),
            "保存配置不得创建 runs/<run_id>/ 执行上下文",
        )
        self.assertIsNone(window.coordinator.background_run)
        self.assertIsNone(window.coordinator.prepared_run)
        self.assertIsNone(window.coordinator.instrument_ctrl)
        self.assertIsNone(window.coordinator.instrument_worker)
        snapshots = [
            path
            for path in self.paths.configuration_snapshots_dir.glob("*/*.json")
            if path.name != "metadata.json"
        ]
        self.assertEqual(len(snapshots), 1)

    def test_loading_a_snapshot_from_welcome_opens_the_workspace_in_that_mode(self):
        """欢迎页加载配置：回填后直接进工作区测试配置页，并按配置切换模式。"""
        self._silence_dialogs()
        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).save(
            "驱放配置", _fully_valid_gui_config(driver_enabled=True)
        )
        window = self._window()
        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)

        with patch(
            "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
            return_value=snapshot,
        ):
            window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertEqual(window.mode_badge.text(), "有驱放测试")
        self.assertIs(window.workspace_binding.driver_mode(), True)
        self.assertTrue(window.test_config_page.test_mode_enabled)
        self.assertTrue(
            window.tab_widget.isTabVisible(window._driver_mapping_tab_index)
        )
        self.assertTrue(
            window.measurement_workspace.stage_rail().is_stage_enabled(
                "driver_mapping"
            )
        )
        self.assertIsNone(window.coordinator.prepared_run)
        self.assertIsNone(window.coordinator.background_run)

    def test_loading_a_snapshot_restores_the_rack_layout_and_back_navigation(self):
        """加载配置后，测试配置 → 电源配置 → 仪器排布都能回退且位置不丢。"""
        self._silence_dialogs()
        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).save(
            "带排布的配置",
            _fully_valid_gui_config(driver_enabled=True),
            rack_slots={"DP8B1519": 4},
        )
        window = self._window()

        with patch(
            "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
            return_value=snapshot,
        ):
            window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertFalse(window.power_page.back_btn.isHidden())
        self.assertEqual(window.power_page.rack_slots(), {"DP8B1519": 4})
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 4})
        self.assertTrue(window.rack_page.next_btn.isEnabled())

        window.test_config_page.previous_step_btn.click()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.power_page)

        window.power_page.back_btn.click()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 4})

        window.rack_page.back_btn.click()
        window.rack_page.finish_transition()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)

    def test_loading_an_old_snapshot_without_layout_fills_default_positions(self):
        """旧快照没有排布元数据：按配置顺序补位，仍可回退并保存。"""
        self._silence_dialogs()
        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).save(
            "旧配置", _fully_valid_gui_config()
        )
        window = self._window()

        with patch(
            "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
            return_value=snapshot,
        ):
            window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        self.assertEqual(window.power_page.rack_slots(), {"DP8B1519": 0})
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 0})
        self.assertFalse(window.power_page.back_btn.isHidden())

    def test_forward_from_instrument_setup_keeps_the_loaded_power_values(self):
        """加载后回到仪表配置页重新扫描：继续前进不能把已加载的电源参数重置。"""
        self._silence_dialogs()
        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).save(
            "带排布的配置",
            _fully_valid_gui_config(),
            rack_slots={"DP8B1519": 4},
        )
        window = self._window()
        with patch(
            "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
            return_value=snapshot,
        ):
            window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        # 按真实向导退到仪表配置页：测试配置 → 电源配置 → 仪器排布 → 仪表配置。
        window.test_config_page.previous_step_btn.click()
        window.power_page.back_btn.click()
        window.rack_page.back_btn.click()
        window.rack_page.finish_transition()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)

        from infrastructure.discovery.instrument_discovery import (
            SCAN_MODE_SIMULATED,
            build_scanner,
        )
        from infrastructure.discovery.simulated_network import demo_idn_responses
        from infrastructure.persistence.instrument_registry import InstrumentRegistry

        # 使用与加载配置一致的设备表：信号源、频谱仪和带 DP8B1519 短标签的电源。
        registry = InstrumentRegistry(
            document={
                "schema_version": 4,
                "instruments": [
                    {
                        "vendor": "Rohde&Schwarz",
                        "model": "SMW200A",
                        "full_code": "105462",
                        "label": "5462",
                        "role": "signal_generator",
                        "status": "online",
                        "known_ips": [],
                    },
                    {
                        "vendor": "Ceyear Technologies",
                        "model": "4082F",
                        "full_code": "QZNI000866",
                        "label": "QZNI0866",
                        "role": "spectrum_analyzer",
                        "status": "online",
                        "known_ips": [],
                    },
                    {
                        "vendor": "RIGOL TECHNOLOGIES",
                        "model": "DP832A",
                        "full_code": "DP8B214901519",
                        "label": "DP8B1519",
                        "role": "power_supply",
                        "status": "online",
                        "known_ips": [],
                    },
                ],
            }
        )
        panel = window.connection_page.discovery_panel
        panel.scanner_factory = lambda _mode: build_scanner(
            registry=registry,
            mode=SCAN_MODE_SIMULATED,
            responses=demo_idn_responses(),
            timeout_s=0.02,
        )
        panel.request_scan()
        self.assertIsNotNone(panel.worker)
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.assertIsNone(panel.worker)
        panel.wait_stack.finish_cycle()
        self.app.processEvents()
        self.app.processEvents()
        if panel.deal_animation.is_running():
            panel.deal_animation.finish()
            self.app.processEvents()
        for card in panel.cards():
            if card.checkable:
                panel.set_card_checked(card.data.heading, True)
        self.app.processEvents()

        window.connection_page.request_next()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 4})

        window.rack_page.finish_transition()
        window.rack_page.next_btn.click()
        window.rack_page.finish_transition()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.power_page)
        channels = window.power_page.build_config()["instruments"]["power_supplies"][
            "DP8B1519"
        ]["channels"]
        self.assertEqual(channels["CH1"]["voltage"]["value"], 2.8)
        self.assertEqual(channels["CH2"]["voltage"]["value"], 28.0)

    def test_loaded_rack_layout_survives_reentering_the_rack_page(self):
        """从仪表配置页重新进入排布页时，本次会话记住的格位要重新应用。"""
        self._silence_dialogs()
        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).save(
            "带排布的配置",
            _fully_valid_gui_config(),
            rack_slots={"DP8B1519": 6},
        )
        window = self._window()
        with patch(
            "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
            return_value=snapshot,
        ):
            window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        from presentation.qt.rack_overview_page import RackOverviewPage

        window.rack_page.enter(
            RackOverviewPage.entries_from_configuration(window.coordinator.config),
            driver_enabled=window._current_driver_mode(),
        )
        self.assertEqual(window.rack_page.slot_assignments(), {})
        window._restore_loaded_rack_layout()
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 6})
        window.rack_page.finish_transition()

    def test_saving_writes_the_current_rack_layout_into_snapshot_metadata(self):
        self._silence_dialogs()
        window = self._window()
        window.power_page.set_rack_slots({"DP8B1519": 6})

        window.save_config()

        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).list()[0]
        self.assertEqual(snapshot.rack_slots, {"DP8B1519": 6})
        self.assertNotIn(
            "rack_slots",
            json.loads(snapshot.configuration_path.read_text(encoding="utf-8")),
            "排布不能写进正式配置文档",
        )

    def test_cancelled_welcome_snapshot_selection_stays_on_welcome(self):
        self._silence_dialogs()
        window = self._window()

        with patch(
            "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
            return_value=None,
        ):
            window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)

    def test_failed_welcome_snapshot_load_stays_on_welcome(self):
        self._silence_dialogs()
        snapshot = FileConfigurationSnapshotRepository(paths=self.paths).save(
            "坏配置", _fully_valid_gui_config()
        )
        window = self._window()
        with patch.object(
            window.coordinator, "load_named_configuration", return_value=False
        ):
            with patch(
                "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
                return_value=snapshot,
            ):
                window.welcome_page.load_config_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)

    def test_saving_a_changed_config_leaves_the_connected_session_untouched(self):
        self._silence_dialogs()
        window = self._window()
        coordinator = window.coordinator
        coordinator._instrument_worker_factory = _RecordingConnectionWorker

        self.assertTrue(coordinator.finalize_configuration())
        old = coordinator._pending_run
        self.assertTrue(coordinator.commit_finalization(_ConnectedPort()))

        self.assertTrue(coordinator.release_instrument_port())
        coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)
        window._sync_finalize_entry()
        self.assertEqual(
            window.test_config_page.finalize_run_btn.text(), "重新连接仪器"
        )

        changed = copy.deepcopy(coordinator.config)
        changed["test_frequencies"] = [2.5]
        window.test_config_page.apply_config(changed)
        window.power_page.apply_config(changed)
        window.save_config()

        # 保存不改写当前执行会话，也不自动重连：按钮回到“连接仪器”。
        self.assertIs(coordinator.prepared_run, old)
        self.assertFalse(coordinator.can_reconnect_current_run())
        self.assertEqual(
            window.test_config_page.finalize_run_btn.text(), "连接仪器"
        )

    def test_finalize_after_saving_a_changed_config_freezes_a_new_context(self):
        self._silence_dialogs()
        window = self._window()
        coordinator = window.coordinator
        coordinator._instrument_worker_factory = _RecordingConnectionWorker
        repository = RunRepository(paths=self.paths)

        self.assertTrue(coordinator.finalize_configuration())
        old = coordinator._pending_run
        self.assertTrue(coordinator.commit_finalization(_ConnectedPort()))

        changed = copy.deepcopy(coordinator.config)
        changed["test_frequencies"] = [2.5]
        window.test_config_page.apply_config(changed)
        window.power_page.apply_config(changed)
        window.save_config()

        window._finalize_run()

        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self.assertFalse(coordinator._reconnecting)
        newer = coordinator._pending_run
        self.assertIsNotNone(newer)
        self.assertNotEqual(newer.run_id, old.run_id)
        self.assertIs(coordinator.instrument_worker.run, newer)
        self.assertIs(coordinator.prepared_run, old)
        self.assertTrue((repository.root / old.run_id).is_dir())
        self.assertTrue((repository.root / newer.run_id).is_dir())

    def test_a_10_configuration_opens_both_pages_read_only(self):
        """步骤 13：1.0 编辑文档只读并提示重新创建；两条编辑入口都不能写盘。"""
        self._silence_dialogs()
        config = _fully_valid_gui_config()
        config["schema_version"] = "1.0"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        window = self._window()

        # 构造即同步：不经过欢迎页也必须已经只读，避免出现可编辑窗口。
        self.assertIn("重新创建", window.test_config_page.read_only_reason)
        self.assertIn("重新创建", window.power_page.read_only_reason)

        window._enter_test_mode(False)
        window._open_test_configuration_page()

        self.assertIn("重新创建", window.test_config_page.read_only_reason)
        self.assertIn("重新创建", window.power_page.read_only_reason)
        self.assertFalse(window.test_config_page.read_only_notice.isHidden())
        self.assertFalse(window.power_page.read_only_notice.isHidden())
        self.assertFalse(window.test_config_page.save_config_btn.isEnabled())
        self.assertFalse(window.test_config_page.finalize_run_btn.isEnabled())
        self.assertFalse(window.power_page.power_section.isEnabled())
        self.assertTrue(window.test_config_page.previous_step_btn.isEnabled())
        # 配置页被登记成协调器的窄接口，而不是控件宿主。
        self.assertIs(window.coordinator.test_config_page, window.test_config_page)

    def test_finalize_enters_the_workspace_only_after_the_connection_succeeds(self):
        """最终按钮承诺“连接仪器”：运行冻结后还要等连接成功才离开测试配置页。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        prepared = self._finalize_with_fake_worker(window)

        self.assertIs(window.coordinator.state, RunFlowState.FINALIZING)
        self.assertIsNone(window.prepared_run, "待提交运行不能提前成为当前运行")
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertFalse(window.test_config_page.finalize_run_btn.isEnabled(), "连接中不能重复提交")

        port = _ConnectedPort()
        window.on_instrument_controller_ready(port)
        window.on_instrument_connected()

        self.assertIs(window.prepared_run, prepared)
        self.assertIs(window.coordinator.instrument_ctrl, port)
        self.assertIs(window.coordinator.state, RunFlowState.CONNECTED)
        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        # 连接成功后的交接：从测试配置页前进到 01 线损测量，而不是停在配置页。
        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        self.assertEqual(window.measurement_workspace.current_stage(), "cable_loss")
        self.assertTrue(window.test_config_page.finalize_run_btn.isEnabled())

    def test_connection_success_hands_over_to_the_cable_loss_stage(self):
        """步骤 7：连接成功只做一次“配置 → 01 线损测量”的交接，不自动开始测量。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)
        window.on_instrument_controller_ready(_ConnectedPort())

        window.on_instrument_connected()

        workspace = window.measurement_workspace
        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        self.assertEqual(workspace.current_stage(), "cable_loss")
        self.assertIs(
            window.status_panel.parentWidget(),
            window.cable_loss_page.status_slot,
        )
        self.assertFalse(
            window.measurement_controller.state.is_active,
            "交接不能自动开始测量",
        )

        # 配置入口仍在：可以从第一个测量阶段回到测试配置页。
        workspace.configuration_btn.click()
        self.app.processEvents()
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)

    def test_reconnect_from_the_configuration_page_hands_over_to_cable_loss(self):
        """步骤 7：真实重连从配置页发起，完成后同样交接 01 线损测量。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        prepared = self._prepare_and_commit(window)
        window.on_instrument_connected()
        window.measurement_workspace.configuration_btn.click()
        self.app.processEvents()
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertTrue(window.coordinator.release_instrument_port())
        window.coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)
        window._sync_finalize_entry()
        window.coordinator._instrument_worker_factory = _RecordingConnectionWorker

        window._finalize_run()

        # 必须走重连分支：不创建新运行，完成后再回到第一个测量阶段。
        self.assertTrue(window.coordinator._reconnecting)
        self.assertIs(window.coordinator.prepared_run, prepared)
        window.on_instrument_controller_ready(_ConnectedPort())
        window.on_instrument_connected()

        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        self.assertEqual(window.measurement_workspace.current_stage(), "cable_loss")

    def test_reconnect_completion_stays_on_the_measurement_page_the_user_is_on(self):
        """步骤 7：重连完成事件不能把已经停在测量页的用户拉回线损页。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        prepared = self._prepare_and_commit(window)
        window.on_instrument_connected()
        window.tab_widget.setCurrentWidget(window.amplifier_page)
        self.app.processEvents()
        self.assertTrue(window.coordinator.release_instrument_port())
        window.coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)
        window._sync_finalize_entry()
        window.coordinator._instrument_worker_factory = _RecordingConnectionWorker

        window._finalize_run()

        self.assertTrue(window.coordinator._reconnecting)
        window.on_instrument_controller_ready(_ConnectedPort())
        window.on_instrument_connected()

        self.assertIs(window.tab_widget.currentWidget(), window.amplifier_page)
        self.assertEqual(window.measurement_workspace.current_stage(), "amplifier")
        self.assertIs(window.coordinator.prepared_run, prepared)

    def test_finalize_stays_on_the_configuration_page_when_the_connection_fails(self):
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)

        window.on_instrument_error("仪器连接失败")

        # 失败补偿：待提交运行被放弃，当前运行不会被半提交为“已创建但无端口”。
        self.assertIsNone(window.prepared_run)
        self.assertIsNone(window.coordinator._pending_run)
        self.assertIs(window.coordinator.state, RunFlowState.CONFIGURING)
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertTrue(window.test_config_page.finalize_run_btn.isEnabled(), "失败后允许重试")

    def test_user_stop_compensates_the_pending_run_without_navigating(self):
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)

        window.on_instrument_stopped("用户取消")

        self.assertIsNone(window.prepared_run)
        self.assertIsNone(window.coordinator._pending_run)
        self.assertIs(window.coordinator.state, RunFlowState.CONFIGURING)
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertTrue(window.test_config_page.finalize_run_btn.isEnabled())

    def test_failed_connection_discards_the_unstarted_run(self):
        """连接未成功时执行上下文只是本次事务的新建目录：补偿要把它撤销干净。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        prepared = window.coordinator.prepare_pending_run()
        self.assertIsNotNone(prepared)
        self.assertTrue(prepared.run_directory.is_dir())

        window.coordinator.fail_finalization("电源型号不符")

        self.assertFalse(prepared.run_directory.exists(), "未开始的运行目录应被撤销")
        self.assertIsNone(window.coordinator.background_run)
        self.assertIsNone(window.prepared_run)
        self.assertIsNone(window.coordinator._pending_run)
        self.assertIs(window.coordinator.state, RunFlowState.CONFIGURING)

    def test_abandoning_a_started_context_blocks_instead_of_deleting_it(self):
        """已开始的运行不能被当作未开始运行撤销：保留目录并要求人工处理。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        prepared = window.coordinator.prepare_pending_run()
        self.assertIsNotNone(prepared)
        self.addCleanup(self._release_started_pending_run, window.coordinator, prepared)
        repository = RunRepository(paths=self.paths)
        baseline = repository.load_manifest(prepared.run_id)
        manifest = baseline.with_status(RunStatus.RUNNING)
        repository.update_manifest(prepared.run_id, manifest, baseline=baseline)

        self.assertFalse(window.coordinator.abandon_pending_run())

        self.assertTrue(prepared.run_directory.is_dir())
        self.assertTrue(window.coordinator.has_pending_run())
        self.assertIs(
            window.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED
        )

    def test_user_stop_with_unconfirmed_cleanup_requires_manual_cleanup(self):
        dialogs = self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)
        window.coordinator.instrument_worker.unreleased_port = _UnconfirmedClosePort()
        self.addCleanup(self._release_test_ports, window.coordinator)

        window.on_instrument_stopped("用户取消")

        # 连接线程未能确认关闭端口：必须进入人工清理，且不允许再次最终化。
        self.assertIs(
            window.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED
        )
        self.assertTrue(window.coordinator.has_unreleased_ports())
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertTrue(window.test_config_page.finalize_run_btn.isEnabled())
        self.assertTrue(dialogs["warning"].called, "清理未完成必须提示用户")

    def test_finished_event_does_not_enter_the_workspace_before_commit(self):
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)

        window.on_instrument_connected()

        # 只有 result 已经原子提交后才导航；单独的完成事件不能宣称成功。
        self.assertIs(window.coordinator.state, RunFlowState.FINALIZING)
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertTrue(window.test_config_page.finalize_run_btn.isEnabled())

    def test_finalize_restores_the_page_when_the_connection_cannot_start(self):
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        with patch.object(
            window.coordinator, "finalize_configuration", return_value=False
        ):
            window._finalize_run()

        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertTrue(window.test_config_page.finalize_run_btn.isEnabled())

    def test_finalize_signal_routes_to_the_coordinator_once(self):
        """测试配置页信号必须由主窗口转给唯一最终化入口，页面不直接调用协调器。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        with patch.object(
            window.coordinator, "finalize_configuration", return_value=False
        ) as finalize:
            window.test_config_page.finalize_run_requested.emit()

        finalize.assert_called_once()

    def test_startup_shows_welcome_and_selection_applies_mode(self):
        self._silence_dialogs()
        window = self._window()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        window._enter_test_mode(True)
        # 选好测试模式后先进“仪器连接配置”页（整屏，不占标签），再进测试配置页。
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertTrue(window.test_config_page.driver_mode_requested())
        self.assertTrue(window.config["driver_mode"]["enabled"])

        self._scan_and_select(window)
        window.connection_page.next_btn.click()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        self.assertEqual(
            [label for label, _ in window.rack_page.board._amplifiers()],
            ["Driver", "DUT"],
            "有驱放测试的链路里 Driver 和 DUT 都要在",
        )
        window.rack_page.finish_transition()
        window.rack_page.next_btn.click()
        # 排布页先把除电源卡片外的内容淡出，再进整屏电源配置页展开通道卡片。
        window.rack_page.finish_transition()
        self.assertIs(window.view_stack.currentWidget(), window.power_page)
        self.assertNotIn(
            "电源配置",
            [
                window.tab_widget.tabText(index)
                for index in range(window.tab_widget.count())
            ],
            "电源配置已经是整屏步骤，不再是标签页",
        )
        window.power_page.finish_card_morph()
        self.assertTrue(window.power_page.intro_visible())

        # 电源配置的下一步才进入工作区的“测试配置”标签页。
        window.power_page.next_btn.click()
        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)

    def test_default_wizard_preserves_motion_through_power_configuration(self):
        """默认启动必须显示欢迎扫色、等待发牌、排布收拢和电源卡片展开。"""
        from PySide6.QtCore import QPoint, QPointF, QRect
        from PySide6.QtGui import QEnterEvent, QImage
        from presentation.qt.main_window import MainWindow
        from presentation.qt.rack_overview_page import RackOverviewPage
        from presentation.qt.welcome_page import ModeChoiceButton

        def image_difference(first, second):
            first = first.convertToFormat(QImage.Format.Format_RGBA8888)
            second = second.convertToFormat(QImage.Format.Format_RGBA8888)
            first_bytes = bytes(first.constBits())
            second_bytes = bytes(second.constBits())
            return sum(a != b for a, b in zip(first_bytes, second_bytes)) / max(
                1, min(len(first_bytes), len(second_bytes))
            )

        self._silence_dialogs()
        window = MainWindow(paths=self.paths)
        self.addCleanup(_destroy_window, window)
        window.resize(1280, 820)
        window.show()
        self.app.processEvents()
        welcome = next(button for button in window.welcome_page.findChildren(ModeChoiceButton)
                       if button.text() == "有驱放测试")
        self.assertTrue(welcome.isVisible())
        point = QPointF(welcome.rect().center())
        self.app.sendEvent(welcome, QEnterEvent(point, point, point))
        welcome._fill_animation.setCurrentTime(200)
        self.assertGreater(welcome._fill, 0.0)
        self.assertLess(welcome._fill, 1.0)
        welcome.click()
        from tests.integration.device_discovery.support import two_supply_factory

        panel = window.connection_page.discovery_panel
        panel.scanner_factory = two_supply_factory
        panel.request_scan()
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.assertIsNone(panel.worker)
        self.assertTrue(panel.wait_stack.isVisible())
        panel.wait_stack.finish_cycle()
        self.app.processEvents()
        self.assertTrue(panel.deal_animation.is_running())
        self.assertFalse(panel.is_interactive())
        panel.deal_animation.finish()
        self.app.processEvents()
        self.assertTrue(panel.is_interactive())
        power_heading = next(
            card.data.heading
            for card in panel.cards()
            if card.checkable and card.data.role == "电源"
        )
        panel.set_card_checked(power_heading, True)
        self.app.processEvents()
        self.assertTrue(window.connection_page.next_btn.isEnabled())
        selected, problems = panel.selected_assignments()
        self.assertFalse(problems, problems)
        self.assertTrue(
            any(item["role"] == "power_supply" for item in selected), selected
        )
        power_card = panel.card_for(power_heading)
        power_start = QRect(
            power_card.mapToGlobal(QPoint(0, 0)), power_card.size()
        )
        original_entries_from_cards = RackOverviewPage.entries_from_cards

        def capture_entries(cards):
            self.assertTrue(
                window.connection_page.isVisible(),
                "卡片起点要在选择页隐藏前读取",
            )
            entries = original_entries_from_cards(cards)
            power_entry = next(
                entry
                for entry in entries
                if entry.role_key == "power_supply"
            )
            self.assertEqual(power_entry.start_rect_global, power_start)
            return entries

        with patch.object(
            RackOverviewPage,
            "entries_from_cards",
            side_effect=capture_entries,
        ):
            window.connection_page.next_btn.click()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        board = window.rack_page.board
        self.assertTrue(board.transition_running())
        self.assertEqual(board.power_supply_ids(), ("DP8B1519",))

        board._animation.setCurrentTime(0)
        first = board.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        board._animation.setCurrentTime(350)
        middle = board.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        board._animation.setCurrentTime(700)
        final = board.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)

        self.assertGreater(
            image_difference(first, middle), 0.01,
            "入场动画中间帧必须有变化，不能仅切换到静止设备码卡片",
        )
        self.assertGreater(
            image_difference(middle, final), 0.01,
            "电源卡片中间帧应继续收拢到最终设备码卡片",
        )

        window.rack_page.place_supply("DP8B1519", 4)
        power_tile_rect = window.rack_page.power_tile_rects_global()["DP8B1519"]
        window.rack_page.next_btn.click()
        self.assertTrue(window.rack_page.next_transition_running())
        original_tile_rects_global = window.rack_page.power_tile_rects_global

        def capture_tile_rects_global():
            self.assertIs(
                window.view_stack.currentWidget(),
                window.rack_page,
                "卡片起点要在排布页隐藏前读取",
            )
            return original_tile_rects_global()

        with patch.object(
            window.rack_page,
            "power_tile_rects_global",
            side_effect=capture_tile_rects_global,
        ):
            window.rack_page.finish_transition()

        self.assertIs(window.view_stack.currentWidget(), window.power_page)
        self.assertTrue(
            window.power_page.card_morph_running(),
            "电源配置页应接手并播放卡片展开过渡",
        )
        item = window.power_page._card_morph.items()[0]
        self.assertEqual(
            item.start.topLeft(),
            window.power_page.mapFromGlobal(power_tile_rect.topLeft()),
        )
        self.assertEqual(
            (item.start.width(), item.start.height()),
            (power_tile_rect.width(), power_tile_rect.height()),
        )
        window.power_page.finish_card_morph()

    def test_first_entry_to_the_power_step_starts_from_default_channels(self):
        """上次保存的电源配置不再带入页面：首次进入全是 OFF / 0 / 2s。"""
        from presentation.qt.power_card import DEFAULT_POWER_ON_DELAY_S

        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self.assertEqual(
            window.power_page.card_wall.supply_card("DP8B1519").channel_mode("CH1"),
            "dut",
            "用例前提：保存的配置里 CH1/CH2 都是 DUT",
        )

        window._open_test_configuration_page()
        window.power_page.finish_card_morph()

        card = window.power_page.card_wall.supply_card("DP8B1519")
        self.assertIsNotNone(card)
        for channel in ("CH1", "CH2"):
            with self.subTest(channel=channel):
                self.assertEqual(card.channel_mode(channel), "off")
                self.assertEqual(
                    card.value_field(channel, "voltage").value(), 0.0
                )
                self.assertEqual(
                    card.value_field(channel, "current").value(), 0.0
                )
                self.assertFalse(
                    card.protection_check(channel, "voltage").isChecked()
                )
                self.assertFalse(
                    card.protection_check(channel, "current").isChecked()
                )
                self.assertAlmostEqual(
                    card.channel_power_delay(channel),
                    DEFAULT_POWER_ON_DELAY_S,
                )
        self.assertEqual(window.power_page.read_drain_channels(), [])
        self.assertEqual(
            window.power_page.build_config()["power_supply_assignment"][
                "dut_amplifier"
            ]["power_plan"]["power_sequence"],
            [],
        )

    def test_connection_page_is_not_a_tab_and_hides_the_status_panel(self):
        """仪器连接配置页占满整个界面：既不在标签栏里，也不显示进度与日志。"""
        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(False)

        pages = [window.tab_widget.widget(index) for index in range(window.tab_widget.count())]
        self.assertNotIn(window.connection_page, pages)
        self.assertTrue(window.status_panel.isHidden())

    def test_workspace_registers_exactly_the_five_remaining_pages(self):
        """步骤 18：标签栏只剩五个注册页，历史运行页不再出现。"""
        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(False)

        definitions = (
            ("test_configuration", "测试配置"),
            ("cable_loss", "线损测量"),
            ("driver_mapping", "驱动映射"),
            ("amplifier", "功放测试"),
            ("visualization", "数据可视化"),
        )
        self.assertEqual(window.tab_widget.count(), len(definitions))
        self.assertEqual(
            tuple(window.pages),
            tuple(key for key, _ in definitions),
            "注册表键与标签顺序一致",
        )
        for index, (key, title) in enumerate(definitions):
            with self.subTest(page=key):
                self.assertEqual(window.tab_widget.tabText(index), title)
                self.assertIs(window.tab_widget.widget(index), window.pages[key])
        titles = [
            window.tab_widget.tabText(index)
            for index in range(window.tab_widget.count())
        ]
        self.assertNotIn("历史运行", titles)
        self.assertNotIn(
            "run_history",
            window.pages,
            "历史运行页不再登记为工作区页面",
        )
        self.assertFalse(
            hasattr(window, "run_history_page"),
            "窗口不再持有历史运行页实例",
        )
        # 无驱放测试只隐藏驱动映射页，页面本身仍在注册表里。
        driver_index = window.tab_widget.indexOf(window.driver_mapping_page)
        self.assertFalse(window.tab_widget.isTabVisible(driver_index))
        window._enter_test_mode(True)
        self.assertTrue(window.tab_widget.isTabVisible(driver_index))
        self.assertEqual(window.tab_widget.count(), len(definitions))

    def test_measurement_workspace_hosts_the_tabs_without_a_tab_bar(self):
        """步骤 5：标签页降级为外壳内容宿主，页头右侧接管测试模式徽标。"""
        from PySide6.QtCore import Qt

        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(False)

        workspace = window.measurement_workspace
        self.assertIs(workspace.content_widget(), window.tab_widget)
        self.assertTrue(window.tab_widget.tabBar().isHidden())
        self.assertIn(window.mode_badge, workspace.right_widgets())
        self.assertIsNone(
            window.tab_widget.cornerWidget(Qt.Corner.TopRightCorner),
            "测试模式徽标不再挂在标签栏角落",
        )

    def test_stage_rail_and_tabs_keep_the_header_in_sync(self):
        """阶段条点击切页；隐藏标签栏后反向切页仍同步页头与阶段条。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window.show()
        self.app.processEvents()
        workspace = window.measurement_workspace
        rail = workspace.stage_rail()

        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertTrue(workspace.is_utility_view())
        self.assertIsNone(workspace.current_stage())
        self.assertFalse(
            workspace.configuration_btn.isEnabled(),
            "已经在测试配置页时“配置”不能留下可点的空动作",
        )

        click_stage(rail, "amplifier")
        self.app.processEvents()

        self.assertIs(window.tab_widget.currentWidget(), window.amplifier_page)
        self.assertEqual(workspace.current_stage(), "amplifier")
        self.assertTrue(workspace.configuration_btn.isEnabled())
        self.assertIs(window.status_panel.parentWidget(), window.amplifier_page.status_slot)

        # 标签页不可见时导航被拒绝，QML 仍以实际当前页为准。
        visualization = window.tab_widget.indexOf(window.visualization_page)
        window.tab_widget.setTabVisible(visualization, False)
        click_stage(rail, "visualization")
        self.assertIs(window.tab_widget.currentWidget(), window.amplifier_page)
        self.assertTrue(stage_button(rail, "amplifier").property("selected"))
        self.assertFalse(stage_button(rail, "visualization").property("selected"))

        window.tab_widget.setCurrentWidget(window.test_config_page)
        self.app.processEvents()

        self.assertTrue(workspace.is_utility_view())
        self.assertIsNone(workspace.current_stage())

    def test_page_stage_summary_reaches_the_rail_and_header(self):
        """步骤 15：页面已经显示的数据变成阶段条/页头摘要，空态不显示假数量。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        workspace = window.measurement_workspace
        stage_button(workspace.stage_rail(), "cable_loss").click()
        self.app.processEvents()

        page = window.cable_loss_page
        page.update_realtime({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.0},
        })
        page.update_realtime({
            "frequency": "3.5",
            "cable_losses": {"cable2": 2.0},
        })
        self.app.processEvents()

        self.assertEqual(
            workspace.stage_rail().summary_for("cable_loss"), "2 频点"
        )
        summary = workspace.stage_summary("cable_loss")
        self.assertIsNotNone(summary)
        self.assertEqual(summary.headline, "2 频点")

        # 总览带按线缆累计：两条频点分别落在线缆1 与线缆2 上。
        self.assertEqual(page.cable_loss_monitor.value_text(0, "maximum"), "1.000")
        self.assertEqual(page.cable_loss_monitor.value_text(1, "maximum"), "2.000")

        page.clear_results()
        self.app.processEvents()

        self.assertEqual(
            workspace.stage_rail().summary_for("cable_loss"), "未开始"
        )
        summary = workspace.stage_summary("cable_loss")
        self.assertIsNotNone(summary)
        self.assertEqual(summary.headline, "未开始")

    def test_stage_rail_keyboard_navigation_still_switches_pages(self):
        """隐藏标签栏后键盘导航由阶段条接管：Space 必须能切页并同步页头。"""
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window.show()
        self.app.processEvents()
        workspace = window.measurement_workspace
        rail = workspace.stage_rail()
        rail.setFocus()
        stage_button(rail, "cable_loss").forceActiveFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClick(rail, Qt.Key.Key_Space)
        self.app.processEvents()

        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        self.assertEqual(workspace.current_stage(), "cable_loss")

    def test_workspace_configuration_action_returns_to_the_configuration_tab(self):
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        stage_button(window.measurement_workspace.stage_rail(), "cable_loss").click()
        self.app.processEvents()

        window.measurement_workspace.configuration_btn.click()
        self.app.processEvents()

        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertTrue(window.measurement_workspace.is_utility_view())
        self.assertFalse(
            window.measurement_workspace.configuration_btn.isEnabled()
        )

    # ---- 步骤 13：阶段切换动效 ------------------------------------------------

    def test_stage_switch_reveals_the_entering_page_in_stage_order(self):
        """向后切从右轻移、向前切从左轻移；配置页 → 01 不播放。"""
        from presentation.qt.motion import RevealDirection
        from presentation.qt.theme import MOTION_REVEAL_MS, TOKENS

        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        with patch("presentation.qt.measurement_workspace.reveal") as reveal_mock:
            reveal_mock.return_value = None
            window.tab_widget.setCurrentWidget(window.cable_loss_page)
            self.app.processEvents()
            reveal_mock.assert_not_called()

            window.tab_widget.setCurrentWidget(window.amplifier_page)
            self.app.processEvents()
            page, direction, duration = reveal_mock.call_args.args
            self.assertIs(page, window.amplifier_page, "只动画进入的页面")
            self.assertIs(direction, RevealDirection.FROM_RIGHT)
            self.assertEqual(duration, MOTION_REVEAL_MS)
            self.assertEqual(
                reveal_mock.call_args.kwargs["background"],
                TOKENS["canvas"],
                "过渡必须先铺页面底色，画布不会在半透明阶段透出黑底",
            )

            window.tab_widget.setCurrentWidget(window.cable_loss_page)
            self.app.processEvents()
            page, direction, _duration = reveal_mock.call_args.args
            self.assertIs(page, window.cable_loss_page)
            self.assertIs(direction, RevealDirection.FROM_LEFT)

    def test_switching_to_the_configuration_page_never_plays_a_transition(self):
        """配置页属于整屏叙事，测量区不重演它的大动画。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        with patch("presentation.qt.measurement_workspace.reveal") as reveal_mock:
            reveal_mock.return_value = None
            window.tab_widget.setCurrentWidget(window.cable_loss_page)
            window.tab_widget.setCurrentWidget(window.amplifier_page)
            self.app.processEvents()
            self.assertEqual(reveal_mock.call_count, 1)

            window.tab_widget.setCurrentWidget(window.test_config_page)
            self.app.processEvents()

            self.assertEqual(
                reveal_mock.call_count, 1, "进入配置页不播放测量区过渡"
            )

    def test_disabling_animations_makes_stage_switches_instant(self):
        """测试与排障用的唯一开关：关掉后切页不再请求过渡。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window.measurement_workspace.set_animations_enabled(False)

        with patch("presentation.qt.measurement_workspace.reveal") as reveal_mock:
            reveal_mock.return_value = None
            window.tab_widget.setCurrentWidget(window.cable_loss_page)
            window.tab_widget.setCurrentWidget(window.amplifier_page)
            self.app.processEvents()

            reveal_mock.assert_not_called()

        window.measurement_workspace.set_animations_enabled(True)

    def test_disabling_animations_also_stops_the_page_readout(self):
        """外壳动效开关同时覆盖页面里自绘的读数条，不只覆盖阶段条。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        # 线损页的统计带没有动效；功放页仍用带淡入与呼吸点的读数条。
        readout = window.amplifier_page.readout

        self.assertTrue(readout.animations_enabled())

        window.measurement_workspace.set_animations_enabled(False)
        self.assertFalse(readout.animations_enabled())

        window.measurement_workspace.set_animations_enabled(True)
        self.assertTrue(readout.animations_enabled())

    def test_default_window_restores_frequency_navigation_for_calibrated_stages(self):
        from presentation.qt.main_window import MainWindow

        self._silence_dialogs()
        window = MainWindow(paths=self.paths)
        self.addCleanup(_destroy_window, window)
        window._enter_test_mode(True)
        window.measurement_workspace.set_animations_enabled(False)
        window.resize(1200, 750)
        window.show()
        window.view_stack.setCurrentWidget(window.workspace_page)
        controller = window.measurement_controller

        try:
            for kind, page, x_key, y_key in (
                (MeasurementKind.DRIVER_MAPPING, window.driver_mapping_page, "input_power_sg", "output_power_driver"),
                (MeasurementKind.AMPLIFIER, window.amplifier_page, "input_power_dut", "output_power_dut"),
            ):
                with self.subTest(kind=kind):
                    window.tab_widget.setCurrentWidget(page)
                    controller._set_state(kind, _measurement_state(kind, MeasurementStatus.RUNNING).view_state)
                    plot = page._realtime_plot_widget
                    strip = quick_control(plot, "measurementFrequencies")
                    self.assertFalse(strip.isVisible())

                    def receive(frequency, gain):
                        controller.signals.data_update.emit({
                            "frequency": frequency,
                            "sweep_data": {x_key: [0.0], y_key: [gain], "gain": [gain]},
                        })

                    receive(2.4, 20.0)
                    receive(2.5, 21.0)
                    self.assertTrue(wait_for_quick(lambda: strip.isVisible() and strip.width() > 150))
                    self.assertTrue(quick_control(plot, "measurementFrequency2.5").property("highlighted"))
                    click_quick_control(plot, "measurementFrequency2.4")
                    receive(2.6, 22.0)
                    plot.flush_pending()
                    self.assertTrue(quick_control(plot, "measurementFrequency2.4").property("highlighted"))
                    self.assertEqual(list(plot.ax2.lines[0].get_ydata()), [20.0])
                    click_quick_control(plot, "plotNextFrequency")
                    click_quick_control(plot, "plotNextFrequency")
                    self.assertEqual(page.realtime_buffer.current()["frequency"], 2.6)
                    self.assertFalse(page.realtime_buffer.user_browsing)
                    click_quick_control(plot, "plotPreviousFrequency")
                    self.assertEqual(page.realtime_buffer.current()["frequency"], 2.5)
                    for frequency in range(3, 23):
                        receive(frequency, 23.0)
                    page.select_frequency(22)
                    self.assertTrue(wait_for_quick(lambda: strip.property("contentX") > 0))
                    button = quick_control(plot, "measurementFrequency22")
                    self.assertTrue(button.property("highlighted"))
                    self.assertLessEqual(button.x() + button.width() - strip.property("contentX"), strip.width() + 1)
                    page.clear_realtime_buffer()
                    self.assertFalse(strip.isVisible())
        finally:
            controller._state = ControllerState()

    def test_an_active_measurement_switches_pages_without_a_transition(self):
        """测量进行中切页必须瞬时，监控与数据不能被 220ms 过场推迟。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window.tab_widget.setCurrentWidget(window.cable_loss_page)
        self.app.processEvents()
        busy_controller = SimpleNamespace(
            state=SimpleNamespace(is_active=True)
        )

        with patch.object(
            window.workspace_binding, "_controller", busy_controller
        ), patch("presentation.qt.measurement_workspace.reveal") as reveal_mock:
            reveal_mock.return_value = None
            window.tab_widget.setCurrentWidget(window.amplifier_page)
            self.app.processEvents()

            reveal_mock.assert_not_called()

    def test_a_new_switch_cancels_the_running_transition(self):
        """同一时刻最多一个过渡：新切换开始前先停掉上一条。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window.tab_widget.setCurrentWidget(window.cable_loss_page)
        self.app.processEvents()
        handle = MagicMock()

        with patch(
            "presentation.qt.measurement_workspace.reveal", return_value=handle
        ) as reveal_mock:
            window.tab_widget.setCurrentWidget(window.amplifier_page)
            self.app.processEvents()
            handle.cancel.assert_not_called()

            window.tab_widget.setCurrentWidget(
                window.visualization_page
            )
            self.app.processEvents()

            self.assertEqual(reveal_mock.call_count, 2)
            handle.cancel.assert_called()

        # 收尾：仍挂着的效果要在窗口销毁前摘掉。
        window.measurement_workspace.set_animations_enabled(False)

    def test_the_transition_effect_is_removed_when_it_finishes(self):
        """默认窗口切换测量阶段时，阶段条滑动，内容过渡结束后摘除绘制效果。"""
        from PySide6.QtCore import QObject
        from presentation.qt.main_window import MainWindow
        from presentation.qt.motion import SlideFadeEffect
        from presentation.qt.theme import MOTION_REVEAL_MS

        self._silence_dialogs()
        window = MainWindow(paths=self.paths)
        self.addCleanup(_destroy_window, window)
        window._enter_test_mode(False)
        window.show()
        window.view_stack.setCurrentWidget(window.workspace_page)
        self.app.processEvents()

        window.tab_widget.setCurrentWidget(window.cable_loss_page)
        self.app.processEvents()
        window.tab_widget.setCurrentWidget(window.amplifier_page)
        rail = window.measurement_workspace.stage_rail()
        slide = rail.rootObject().findChild(QObject, "stageSlide")
        self.assertTrue(slide.property("running"))
        self.app.processEvents()

        effect = window.amplifier_page.graphicsEffect()
        self.assertIsInstance(effect, SlideFadeEffect)
        handle = window.measurement_workspace.page_reveal_handle()
        self.assertIs(handle.effect(), effect)
        self.assertTrue(handle.is_running())

        handle.animation().setCurrentTime(MOTION_REVEAL_MS)

        self.assertIsNone(
            window.amplifier_page.graphicsEffect(),
            "过渡结束后必须摘除效果，不能拖慢后续绘制",
        )

    # ---- 步骤 14：运行中的微动效与完成收束 --------------------------------

    def test_progress_hairline_follows_measurement_activity(self):
        """进度发丝线只在活动测量时出现，数值来自已有的 progress 信号。"""
        self._silence_dialogs()
        window = self._connected_window()
        window.show()
        window.view_stack.setCurrentWidget(window.workspace_page)
        self.app.processEvents()
        workspace = window.measurement_workspace

        self.assertFalse(workspace.progress_active())

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.PREPARING
        )

        self.assertTrue(workspace.progress_active())
        self.assertTrue(pulse_running(workspace.stage_rail()))

        window.measurement_controller.signals.progress.emit(46)
        self.app.processEvents()
        self.assertEqual(workspace.progress_value(), 46)

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )

        self.assertFalse(workspace.progress_active())
        self.assertFalse(pulse_running(workspace.stage_rail()))
        self.assertEqual(workspace.progress_value(), 0)

    def test_completion_feedback_plays_once_and_motion_stops_on_configuration(self):
        self._silence_dialogs()
        window = self._connected_window()
        window.show()
        window.view_stack.setCurrentWidget(window.workspace_page)
        self.app.processEvents()
        workspace = window.measurement_workspace
        rail = workspace.stage_rail()

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING
        )
        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )

        self.assertTrue(completion_running(rail, "cable_loss"))

        self.assertTrue(wait_for_quick(
            lambda: not completion_running(rail, "cable_loss"),
            timeout_ms=MOTION_COMPLETE_MS + 1000,
        ))

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )
        self.assertFalse(
            completion_running(rail, "cable_loss"), "重复写入完成态不重播完成动效"
        )

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING
        )
        self.assertTrue(pulse_running(rail))

        window.measurement_workspace.configuration_btn.click()
        self.app.processEvents()

        self.assertTrue(workspace.is_utility_view())
        self.assertFalse(
            pulse_running(rail),
            "切到配置页时阶段条动画必须停止，不能留在后台空转",
        )

    def test_completion_while_the_configuration_page_is_open_is_static(self):
        """配置页把阶段条降为参考信息：此时完成直接显示终态。"""
        self._silence_dialogs()
        window = self._connected_window()
        window.show()
        window.view_stack.setCurrentWidget(window.workspace_page)
        self.app.processEvents()
        workspace = window.measurement_workspace
        rail = workspace.stage_rail()

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING
        )
        workspace.configuration_btn.click()
        self.app.processEvents()
        self.assertTrue(workspace.is_utility_view())

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )

        self.assertIs(rail.state_for("cable_loss"), StageState.COMPLETED)
        self.assertFalse(
            completion_running(rail, "cable_loss"),
            "没有当前阶段时不播放完成动效",
        )

    def test_closing_the_window_stops_the_running_micro_motion(self):
        self._silence_dialogs()
        window = self._connected_window()
        window.show()
        window.view_stack.setCurrentWidget(window.workspace_page)
        self.app.processEvents()
        rail = window.measurement_workspace.stage_rail()

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING
        )
        self.assertTrue(pulse_running(rail))

        window.close()
        self.app.processEvents()

        self.assertFalse(
            pulse_running(rail), "窗口关闭后不能留下呼吸计时器"
        )
        self.assertFalse(completion_running(rail, "cable_loss"))

    # ---- 步骤 8：controller 状态 → 阶段条 ------------------------------------

    def _connected_window(self):
        """完成一次真实“连接提交”，返回停在 01 线损页的窗口。"""
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)
        window.on_instrument_controller_ready(_ConnectedPort())
        window.on_instrument_connected()
        return window

    def _emit_measurement_state(self, window, kind, status):
        """像真实 controller 一样推送状态快照，让窗口的信号接线自己折叠。"""
        window.measurement_controller.signals.state_changed.emit(
            _measurement_state(kind, status)
        )
        self.app.processEvents()

    def test_running_measurement_marks_its_stage_active(self):
        self._silence_dialogs()
        window = self._connected_window()
        rail = window.measurement_workspace.stage_rail()
        current_page = window.tab_widget.currentWidget()

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.PREPARING
        )
        self.assertIs(rail.state_for("cable_loss"), StageState.ACTIVE)

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING
        )
        self.assertIs(rail.state_for("cable_loss"), StageState.ACTIVE)
        self.assertIs(
            window.tab_widget.currentWidget(),
            current_page,
            "阶段状态变化不能顺带切页",
        )

    def test_completed_stage_is_kept_when_the_next_stage_starts(self):
        self._silence_dialogs()
        window = self._connected_window()
        rail = window.measurement_workspace.stage_rail()

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )
        self._emit_measurement_state(
            window, MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING
        )

        self.assertIs(rail.state_for("cable_loss"), StageState.COMPLETED)
        self.assertIs(rail.state_for("amplifier"), StageState.ACTIVE)

    def test_failure_and_stop_map_to_distinct_stage_states(self):
        self._silence_dialogs()
        window = self._connected_window()
        rail = window.measurement_workspace.stage_rail()

        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.FAILED
        )
        self._emit_measurement_state(
            window, MeasurementKind.AMPLIFIER, MeasurementStatus.CANCELLED
        )
        self._emit_measurement_state(
            window,
            MeasurementKind.DRIVER_MAPPING,
            MeasurementStatus.EMERGENCY_STOPPED,
        )

        self.assertIs(rail.state_for("cable_loss"), StageState.FAILED)
        self.assertIs(rail.state_for("amplifier"), StageState.STOPPED)
        self.assertIs(
            rail.state_for("driver_mapping"),
            StageState.STOPPED,
            "无驱放测试停用的阶段仍保留已停止运行状态，重新启用后不会丢",
        )
        self.assertIs(
            rail.display_state_for("driver_mapping"),
            StageState.DISABLED,
            "停用显示仍由 enabled 派生，不是运行状态",
        )

    def test_terminal_worker_window_keeps_start_and_load_closed_until_finished(self):
        """D-147：终态后、worker 收尾前，开始/加载保持关闭；thread_finished 后恢复。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        controller = window.measurement_controller
        self.addCleanup(setattr, controller, "_worker", None)
        targets = (
            (
                MeasurementKind.AMPLIFIER,
                window.amplifier_page,
                window.amplifier_page.amplifier_test_btn,
                window.amplifier_page.load_data_btn,
            ),
            (
                MeasurementKind.DRIVER_MAPPING,
                window.driver_mapping_page,
                window.driver_mapping_page.driver_mapping_btn,
                window.driver_mapping_page.load_data_btn,
            ),
        )
        for kind, page, start_btn, load_btn in targets:
            with self.subTest(kind=kind):
                controller._worker = object()  # 终态已到，线程尚未收尾
                controller._set_state(
                    kind, _measurement_state(kind, MeasurementStatus.COMPLETED).view_state
                )
                self.app.processEvents()
                self.assertFalse(start_btn.isEnabled())
                self.assertFalse(load_btn.isEnabled())
                controller._worker = None
                controller.signals.thread_finished.emit()
                self.app.processEvents()
                self.assertTrue(start_btn.isEnabled())
                self.assertTrue(load_btn.isEnabled())

    def test_stage_states_survive_page_switches(self):
        self._silence_dialogs()
        window = self._connected_window()
        rail = window.measurement_workspace.stage_rail()
        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )

        stage_button(rail, "amplifier").click()
        self.app.processEvents()
        window.measurement_workspace.configuration_btn.click()
        self.app.processEvents()

        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertIs(rail.state_for("cable_loss"), StageState.COMPLETED)
        self.assertIs(rail.state_for("amplifier"), StageState.PENDING)

    def test_a_new_run_resets_the_previous_stage_states(self):
        """换 run 由步骤 6 的身份同步入口驱动：新 run 的第一件事是清空阶段状态。"""
        self._silence_dialogs()
        window = self._connected_window()
        first_run_id = window.coordinator.current_run_id()
        rail = window.measurement_workspace.stage_rail()
        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )
        self.assertIs(rail.state_for("cable_loss"), StageState.COMPLETED)

        # 修改频点并保存；再次最终化时为这份新配置冻结第二个执行上下文。
        changed = copy.deepcopy(window.coordinator.config)
        changed["test_frequencies"] = [2.5]
        window.test_config_page.apply_config(changed)
        window.power_page.apply_config(changed)
        window.save_config()

        window._finalize_run()
        newer = window.coordinator._pending_run
        self.assertNotEqual(newer.run_id, first_run_id)
        window.on_instrument_controller_ready(_ConnectedPort())
        window.on_instrument_connected()

        self.assertEqual(window.coordinator.current_run_id(), newer.run_id)
        run_state = window.workspace_binding.run_state()
        self.assertEqual(run_state.run_id(), newer.run_id)
        self.assertIs(
            rail.state_for("cable_loss"),
            StageState.PENDING,
            "上一轮 run 的完成态不能带进新 run",
        )
        self.assertEqual(
            dict(run_state.snapshot()),
            {key: StageState.PENDING for key in run_state.stage_keys()},
        )

    def test_returning_to_welcome_clears_stage_states(self):
        self._silence_dialogs()
        window = self._connected_window()
        rail = window.measurement_workspace.stage_rail()
        self._emit_measurement_state(
            window, MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED
        )

        window._return_to_welcome()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertIsNone(window.workspace_binding.run_state().run_id())
        self.assertIs(rail.state_for("cable_loss"), StageState.PENDING)

    def test_connected_run_shows_a_readable_start_time_in_the_console(self):
        """连接成功后用户看到运行时间；原始 run_id 不再进入顶栏。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)

        prepared = self._finalize_with_fake_worker(window)
        window.on_instrument_controller_ready(_ConnectedPort())
        window.on_instrument_connected()

        page = window.cable_loss_page
        window.tab_widget.setCurrentIndex(window.tab_widget.indexOf(page))
        self.app.processEvents()

        self.assertIs(window.prepared_run, prepared)
        self.assertFalse(
            hasattr(window.measurement_workspace, "run_identity_label")
        )
        self.assertNotEqual(page.console.run_time_text(), prepared.run_id)
        self.assertEqual(page.console.run_id_tooltip(), prepared.run_id)
        self.assertEqual(window.mode_badge.text(), "无驱放测试")

    def test_measurement_console_shows_the_connected_run_and_archive(self):
        """真实窗口里控制台读到的是协调器的当前运行，而不是页面自己猜的身份。"""
        self._silence_dialogs()
        window = self._connected_window()
        page = window.cable_loss_page
        window.tab_widget.setCurrentIndex(window.tab_widget.indexOf(page))
        self.app.processEvents()
        run_id = window.coordinator.current_run_id()

        self.assertIsNotNone(run_id)
        self.assertNotEqual(page.console.run_time_text(), run_id)
        self.assertEqual(page.console.run_id_tooltip(), run_id)
        self.assertIs(page.console.check_state("执行会话"), CheckState.READY)
        self.assertIs(page.console.check_state("结果归档"), CheckState.READY)
        self.assertIn(run_id, page.console._directory_value.toolTip())

    def test_returning_to_welcome_clears_the_session_identity_and_mode(self):
        """回到欢迎页后不能再挂着上一轮的 run 与模式。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._finalize_with_fake_worker(window)
        window.on_instrument_controller_ready(_ConnectedPort())
        window.on_instrument_connected()
        self.assertIsNotNone(window.coordinator.current_run_id())

        window._return_to_welcome()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertIsNone(window.coordinator.current_run_id())
        self.assertEqual(window.mode_badge.text(), "未选择测试模式")

    def test_returning_to_welcome_resets_the_driver_mode_state(self):
        """回到欢迎页不只是清文案：驱动页、阶段条和徽标一起复位。"""
        self._silence_dialogs()
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)),
            encoding="utf-8",
        )
        window = self._window()
        window._enter_test_mode(True)
        prepared = self._prepare_and_commit(window)
        window.on_instrument_connected()

        rail = window.measurement_workspace.stage_rail()
        index = window._driver_mapping_tab_index
        self.assertIsNotNone(prepared)
        self.assertTrue(window.tab_widget.isTabVisible(index))
        self.assertTrue(rail.is_stage_enabled("driver_mapping"))

        window._return_to_welcome()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertFalse(window.tab_widget.isTabVisible(index))
        self.assertFalse(rail.is_stage_enabled("driver_mapping"))
        self.assertEqual(window.mode_badge.text(), "未选择测试模式")

    def test_new_mode_selection_is_not_overridden_by_the_previous_run(self):
        """返回欢迎页后选择新模式，旧运行的驱动模式不能把界面改回去。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self._prepare_and_commit(window)
        window.on_instrument_connected()
        window._return_to_welcome()
        self.assertIsNone(
            window.coordinator.prepared_run, "返回欢迎页必须先放弃旧运行身份"
        )
        window._enter_test_mode(True)

        rail = window.measurement_workspace.stage_rail()
        index = window._driver_mapping_tab_index
        self.assertTrue(window.tab_widget.isTabVisible(index))
        self.assertTrue(rail.is_stage_enabled("driver_mapping"))
        self.assertEqual(window.mode_badge.text(), "有驱放测试")

        window._sync_finalize_entry()

        self.assertTrue(window.tab_widget.isTabVisible(index))
        self.assertTrue(rail.is_stage_enabled("driver_mapping"))
        self.assertEqual(window.mode_badge.text(), "有驱放测试")

    def test_new_no_driver_mode_reaches_the_rack_and_amplifier_pages(self):
        """步骤 1 验收：旧运行 A 之后选相反模式 B，排布页与功放页都按 B 呈现。

        徽标与标签页在上一轮已经覆盖；这里盯住两个曾从旧运行推导模式的消费者：
        仪器排布页的链路和功放页“加载数据”里的驱放项。
        """
        self._silence_dialogs()
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)),
            encoding="utf-8",
        )
        window = self._window()
        window._enter_test_mode(True)
        self.assertIsNotNone(self._prepare_and_commit(window))
        window.on_instrument_connected()
        self.assertTrue(
            window.coordinator.amplifier_driver_mode(),
            "旧运行 A 仍冻结着有驱放模式，配置 UI 不能继续读它",
        )

        window._return_to_welcome()
        window._enter_test_mode(False)

        window._open_rack_overview_page()
        self.assertFalse(window.rack_page.board._driver_enabled)
        self.assertEqual(
            [label for label, _rect in window.rack_page.board._amplifiers()],
            ["DUT"],
            "无驱放测试的排布链路里不能出现 Driver",
        )

        window.amplifier_page.on_activated()
        self.assertEqual(
            [target.key for target in window.amplifier_page._load_targets()],
            ["cable_loss"],
            "无驱放测试的“加载数据”里不能再出现驱放一项",
        )
        self.assertIn(
            "无驱放模式不使用",
            [
                check.detail
                for check in window.amplifier_page.console.checks()
                if check.label == "驱动映射结果"
            ][0],
        )

    def test_new_driver_mode_restores_the_driver_chain_and_mapping_entry(self):
        """反向：旧运行无驱放，重新选有驱放后排布页与功放页一起恢复。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        self.assertIsNotNone(self._prepare_and_commit(window))
        window.on_instrument_connected()
        self.assertFalse(window.coordinator.amplifier_driver_mode())

        window._return_to_welcome()
        window._enter_test_mode(True)

        window._open_rack_overview_page()
        self.assertTrue(window.rack_page.board._driver_enabled)
        self.assertEqual(
            [label for label, _rect in window.rack_page.board._amplifiers()],
            ["Driver", "DUT"],
        )

        window.amplifier_page.on_activated()
        self.assertEqual(
            [target.key for target in window.amplifier_page._load_targets()],
            ["cable_loss", "driver_mapping"],
        )

    def test_full_mode_switch_after_abandoning_a_connected_run(self):
        """步骤 7：A 连接 → 返回欢迎页清理 A → 选相反模式 B → UI 按 B、入口拒绝旧运行。"""
        dialogs = self._silence_dialogs()
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)),
            encoding="utf-8",
        )
        window = self._window()
        window._enter_test_mode(True)
        old_run = window.coordinator.prepare_pending_run()
        self.assertIsNotNone(old_run)
        old_port = _ConnectedPort()
        self.assertTrue(window.coordinator.commit_finalization(old_port))
        window.on_instrument_connected()
        self.assertIs(window.coordinator.resolve_measurement_run(), old_run)
        self.assertEqual(window.mode_badge.text(), "有驱放测试")
        self.assertTrue(window.coordinator.amplifier_driver_mode())

        window._return_to_welcome()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertEqual(old_port.close_calls, 1)
        self.assertIsNone(window.coordinator.prepared_run)
        self.assertIsNone(window.coordinator.instrument_ctrl)
        self.assertIs(window.coordinator.state, RunFlowState.DEVICE_SELECTION)
        self.assertEqual(window.mode_badge.text(), "未选择测试模式")
        self.assertTrue(old_run.run_directory.is_dir(), "放弃会话不能删掉运行目录")

        window._enter_test_mode(False)
        self.assertEqual(window.mode_badge.text(), "无驱放测试")

        window._open_rack_overview_page()
        self.assertFalse(window.rack_page.board._driver_enabled)
        self.assertEqual(
            [label for label, _rect in window.rack_page.board._amplifiers()],
            ["DUT"],
            "新模式 B 的排布链路里不能沿用旧运行的 Driver",
        )
        window.amplifier_page.on_activated()
        self.assertEqual(
            [target.key for target in window.amplifier_page._load_targets()],
            ["cable_loss"],
            "新模式 B 的“加载数据”里不能再出现驱放一项",
        )
        self.assertIn(
            "无驱放模式不使用",
            [
                check.detail
                for check in window.amplifier_page.console.checks()
                if check.label == "驱动映射结果"
            ][0],
        )

        # 新会话尚未连接：测量入口必须拒绝，不能把旧运行的契约交给页面。
        dialogs["critical"].reset_mock()
        self.assertIsNone(window.coordinator.resolve_measurement_run())
        dialogs["critical"].assert_called_once()
        self.assertIn("尚未创建执行会话", dialogs["critical"].call_args.args[2])

        dialogs["critical"].reset_mock()
        window.cable_loss_page.start_measurement()
        self.assertFalse(window.measurement_controller.state.is_active)
        dialogs["critical"].assert_called()
        self.assertTrue(
            any(
                "尚未创建执行会话" in call.args[2]
                for call in dialogs["critical"].call_args_list
            ),
            "测量入口必须说明没有可用的当前运行",
        )

    def test_abandoned_run_stays_on_disk_without_a_config_page_reentry(self):
        """返回欢迎页只清会话身份；配置页不再提供按 run_id 重新打开的入口。"""
        self._silence_dialogs()
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)),
            encoding="utf-8",
        )
        window = self._window()
        window._enter_test_mode(True)
        old_run = self._prepare_and_commit(window)
        window.on_instrument_connected()
        self.assertTrue(old_run.run_directory.is_dir())

        window._return_to_welcome()
        self.assertIsNone(window.coordinator.prepared_run)
        self.assertTrue(old_run.run_directory.is_dir(), "返回欢迎页不能删运行目录")
        self.assertFalse(hasattr(window.test_config_page, "load_run_requested"))

    def test_coordinator_can_still_reopen_a_frozen_context_internally(self):
        """执行上下文的重新打开保留在协调器内部，不再由配置页驱动界面身份。"""
        from app.gui_runtime import prepare_configuration

        self._silence_dialogs()
        run_id = "20261113T010203Z_loaddrv"
        driver_config = self.root / "driver-config.json"
        driver_config.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)),
            encoding="utf-8",
        )
        prepare_configuration(
            str(driver_config),
            run_id=run_id,
            run_repository=RunRepository(paths=self.paths),
        )

        window = self._window()
        window._enter_test_mode(False)

        prepared = window.coordinator.load_prepared_run(run_id)
        self.app.processEvents()

        self.assertIsNotNone(prepared)
        self.assertEqual(window.coordinator.current_run_id(), run_id)
        self.assertTrue(window.coordinator.amplifier_driver_mode())
        self.assertIs(window.coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_no_driver_mode_disables_the_driver_mapping_stage(self):
        """无驱放测试：02 号阶段保留但停用，启用后恢复可点。"""
        from presentation.qt.measurement_stage import StageState

        self._silence_dialogs()
        window = self._window()
        rail = window.measurement_workspace.stage_rail()

        window._enter_test_mode(False)
        self.assertFalse(rail.is_stage_enabled("driver_mapping"))
        self.assertIs(
            rail.display_state_for("driver_mapping"), StageState.DISABLED
        )

        window._enter_test_mode(True)
        self.assertTrue(rail.is_stage_enabled("driver_mapping"))
        self.assertIs(
            rail.display_state_for("driver_mapping"), StageState.PENDING
        )

    def test_visualization_activation_refreshes_report_availability(self):
        """移除历史页后，切回数据可视化仍按最新报告状态刷新按钮。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        page = window.visualization_page
        service = _StaticReportLocation(
            ResultReportLocation(
                RESULT_ID,
                ResultReportState.MISSING,
                reason="报告缺失",
            )
        )
        page.run_history_service = service
        page.chooser = _loaded_amplifier_result

        self.assertTrue(page.load_test_data())
        self.assertTrue(wait_for_quick(
            lambda: len(service.result_ids) == 1 and not page.busy, 5000
        ), "首次报告定位未在有界时间内完成")
        self.assertFalse(page.open_report_button.isEnabled())
        self.assertEqual(service.result_ids, [RESULT_ID])

        # 切离可视化页后报告在别处补生成；切回时激活钩子必须重新定位。
        window.tab_widget.setCurrentWidget(window.cable_loss_page)
        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        service.report = ResultReportLocation(
            RESULT_ID,
            ResultReportState.AVAILABLE,
            location=REPORT_LOCATION,
        )
        window.tab_widget.setCurrentWidget(page)

        self.assertIs(window.tab_widget.currentWidget(), page)
        self.assertTrue(wait_for_quick(
            lambda: len(service.result_ids) == 2 and not page.busy, 5000
        ), "重新激活后的报告定位未在有界时间内完成")
        self.assertTrue(page.open_report_button.isEnabled())
        self.assertEqual(service.result_ids, [RESULT_ID, RESULT_ID])

    def test_previous_step_returns_to_the_power_configuration_page(self):
        """测试配置页的“上一步”回上一级电源配置页，“下一步”再回到同一标签页。"""
        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(True)
        self._scan_and_select(window)
        window.connection_page.next_btn.click()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        window.rack_page.finish_transition()
        window.rack_page.next_btn.click()
        window.rack_page.finish_transition()
        self.assertIs(window.view_stack.currentWidget(), window.power_page)
        window.power_page.finish_card_morph()
        power_before_step_away = copy.deepcopy(window.power_page.build_config())
        window.power_page.next_btn.click()
        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        window.test_config_page.freq_start.setValue(12.5)

        window.test_config_page.previous_step_btn.click()

        self.assertIs(
            window.view_stack.currentWidget(),
            window.power_page,
            "“上一步”只退一级，不能越过电源配置页回到仪表配置页",
        )
        self.assertEqual(
            window.power_page.build_config(),
            power_before_step_away,
            "返回电源配置页不能重置已经填好的电源参数",
        )

        window.power_page.next_btn.click()

        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertEqual(
            window.test_config_page.freq_start.value(),
            12.5,
            "往返电源配置页不能丢掉测试配置页已经填好的参数",
        )

    def test_rack_previous_step_returns_to_the_same_selection_result(self):
        """仪器排布页的“上一步”回到本次选择结果，卡片与勾选都还在。"""
        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(True)
        panel = self._scan_and_select(window)
        checked = {card.data.heading for card in panel.cards() if card.is_checked()}
        self.assertTrue(checked, "用例前提：本次结果里至少勾选一台设备")

        window.connection_page.next_btn.click()
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        window.rack_page.finish_transition()

        window.rack_page.back_btn.click()
        # 反向动画播完前仍停在排布页。
        self.assertIs(window.view_stack.currentWidget(), window.rack_page)
        window.rack_page.finish_transition()

        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertEqual(panel.box_state(), "results", "返回后不能退回“查找设备”画面")
        self.assertTrue(panel.cards(), "本次扫描出的卡片要留在结果区")
        self.assertEqual(
            {card.data.heading for card in panel.cards() if card.is_checked()},
            checked,
            "返回后勾选保持原样，用户可以直接改选再进入排布",
        )

    def test_two_supplies_in_one_run_are_both_frozen_with_their_identity(self):
        """步骤 10：DUT 与驱动功放各用一台电源时，两台都进运行快照（各带身份）。

        分配下拉框只选电源（步骤 9 的页面形状），通道是这台电源的固定 CH1/CH2；
        因此这里让驱动功放走``DP8B0885``、DUT 走 ``DP8B1519``，快照里两条独立条目。
        """
        self._silence_dialogs()
        saved = _fully_valid_gui_config()
        saved["driver_mode"] = {"enabled": True, "max_input_power": 10.0}
        saved["instruments"]["power_supplies"]["DP8B0885"] = {
            "label": "DP8B0885",
            "model": "DP832A",
            "full_code": "DP8B174400885",
            "device_key": "rigol technologies:dp8b174400885",
            "address": "sim::ps2",
            "enabled": True,
            "channels": {"CH1": {"voltage": {"value": 5.0}, "current": {"value": 0.5}}},
        }
        saved["device_bindings"]["power_supplies"]["DP8B0885"] = {
            "device_key": "rigol technologies:dp8b174400885",
            "full_code": "DP8B174400885",
            "model": "DP832A",
            "visa_address": "sim::ps2",
            "source": "scan",
        }
        # 页面的连接只来自设备绑定：把 DUT 那台的地址落到绑定里，两台都能写进快照。
        saved["device_bindings"]["power_supplies"]["DP8B1519"]["visa_address"] = "sim::ps1"
        saved["device_bindings"]["power_supplies"]["DP8B1519"]["model"] = "DP832A"
        saved["power_supply_assignment"]["driver_amplifier"] = {
            "power_plan": {
                "power_sequence": [
                    {"supply_id": "DP8B0885", "channel": "CH1"},
                    {"supply_id": "DP8B0885", "channel": "CH2"},
                ],
                "inter_channel_delay_s": 0.0,
            }
        }
        self.config_path.write_text(json.dumps(saved), encoding="utf-8")

        window = self._window()
        # 创建运行需要驱放模式打开（页面只在驱放模式下提交驱动功放上电计划）。
        window._enter_test_mode(True)
        prepared = self._prepare_and_commit(window)

        self.assertIsNotNone(prepared)
        mapping = prepared.configuration.run_mapping
        self.assertEqual(sorted(mapping.power_supplies), ["DP8B0885", "DP8B1519"])
        self.assertEqual(mapping.power_supplies["DP8B0885"].full_code, "DP8B174400885")
        self.assertEqual(mapping.power_supplies["DP8B0885"].visa_address, "sim::ps2")
        self.assertEqual(
            mapping.dut_power_plan["power_sequence"],
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
        )

    def test_no_driver_mode_drops_a_saved_driver_plan_and_still_creates_a_run(self):
        self._silence_dialogs()
        saved = _fully_valid_gui_config()
        saved["driver_mode"] = {"enabled": True, "max_input_power": 10.0}
        saved["power_supply_assignment"]["driver_amplifier"] = {
            "power_plan": {
                "power_sequence": [{"supply_id": "DP8B1519", "channel": "CH1"}],
                "inter_channel_delay_s": 0.0,
            },
        }
        self.config_path.write_text(json.dumps(saved), encoding="utf-8")

        window = self._window()
        window._enter_test_mode(False)

        self.assertFalse(window.power_page.driver_power_plan_editor.is_active)
        self.assertEqual(
            window.power_page.build_config()["power_supply_assignment"][
                "driver_amplifier"
            ]["power_plan"]["power_sequence"],
            [],
            "关闭驱放后不再提交驱动功放计划",
        )
        prepared = self._prepare_and_commit(window)

        self.assertIsNotNone(prepared)
        self.assertFalse(prepared.configuration.test_plan.driver_enabled)

    def test_driver_mode_activates_an_empty_plan_meaning_external_power(self):
        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(True)

        self.assertTrue(window.power_page.driver_power_plan_editor.is_active)
        self.assertEqual(
            window.power_page.driver_power_plan_editor.read_plan()["power_sequence"],
            [],
            "现场配置没有本机驱动供电通道：计划留空即驱放自带供电",
        )

    def test_instrument_setup_page_return_link_routes_to_welcome(self):
        """步骤 4/6：返回欢迎页只保留仪表配置页入口，并清掉本次扫描结果。"""
        dialogs = self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window.test_config_page.freq_start.setValue(9.0)
        window.test_config_page.freq_stop.setValue(9.0)
        panel = self._scan_and_select(window)
        self.assertGreater(panel.card_count(), 0)

        window.connection_page.return_welcome_requested.emit()
        self.app.processEvents()

        dialogs["question"].assert_not_called()
        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertEqual(panel.card_count(), 0, "本次设备结果不能留到下一次会话")
        self.assertIs(window.coordinator.state, RunFlowState.DEVICE_SELECTION)
        self.assertIsNone(window.coordinator.prepared_run)

    def test_returning_to_welcome_after_a_connected_run_releases_the_port(self):
        """步骤 6：返回欢迎页先释放已连接端口，再清空本窗口的运行身份。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        prepared = window.coordinator.prepare_pending_run()
        port = _ConnectedPort()
        self.assertTrue(window.coordinator.commit_finalization(port))
        window.on_instrument_connected()
        # 真实路径：仪器排布页的“上一步”；这里直接调同一入口。
        window._return_to_connection_page(keep_results=True)
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)

        window.connection_page.return_welcome_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertEqual(port.close_calls, 1, "返回前必须关闭本次连接的端口")
        self.assertIsNone(window.coordinator.instrument_ctrl)
        self.assertIsNone(window.coordinator.prepared_run)
        self.assertNotEqual(window.coordinator.current_run_id(), prepared.run_id)
        self.assertIs(window.coordinator.state, RunFlowState.DEVICE_SELECTION)

    def test_failed_port_cleanup_keeps_the_setup_page_and_the_session(self):
        """步骤 6：端口清理失败不能进入欢迎页，旧运行与端口引用都要保留。"""
        dialogs = self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        prepared = window.coordinator.prepare_pending_run()
        self.assertTrue(
            window.coordinator.commit_finalization(_UnconfirmedClosePort())
        )
        self.addCleanup(self._release_test_ports, window.coordinator)
        window.on_instrument_connected()
        window._return_to_connection_page(keep_results=True)
        self.assertIs(window.view_stack.currentWidget(), window.connection_page)

        window.connection_page.return_welcome_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.connection_page)
        self.assertIs(window.coordinator.prepared_run, prepared)
        self.assertEqual(window.coordinator.current_run_id(), prepared.run_id)
        self.assertTrue(prepared.run_directory.is_dir(), "清理失败不能丢运行目录")
        self.assertIsNone(window.coordinator.instrument_ctrl)
        self.assertEqual(window.coordinator.unreleased_port_count(), 1)
        self.assertIs(
            window.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED
        )
        dialogs["warning"].assert_called()
        self.assertEqual(dialogs["warning"].call_args.args[1], "无法返回欢迎页")

    def test_returning_to_welcome_during_a_scan_discards_the_late_result(self):
        """步骤 6：扫描中返回先作废本轮查找，迟到的结果不能写回页面。"""
        import threading

        from tests.integration.device_discovery.support import scanner_factory

        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        gate = threading.Event()
        base_factory = scanner_factory

        class _GatedScanner:
            def __init__(self, scanner):
                self.scanner = scanner

            def set_cancel_event(self, event):
                self.scanner.set_cancel_event(event)

            def request_cancel(self):
                self.scanner.request_cancel()

            def scan(self, subnet, progress=None):
                gate.wait(5)
                return self.scanner.scan(subnet, progress=progress)

        panel = window.connection_page.discovery_panel
        panel.scanner_factory = lambda mode: _GatedScanner(base_factory(mode))
        panel.request_scan()
        self.assertIsNotNone(panel.worker)
        self.assertTrue(panel.is_scanning())

        window.connection_page.return_welcome_requested.emit()
        self.app.processEvents()

        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        worker = panel.worker
        self.assertIsNotNone(worker)
        gate.set()
        worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()

        self.assertIsNone(panel.worker)
        self.assertEqual(panel.card_count(), 0, "作废扫描的迟到结果不能补回页面")
        self.assertIsNone(window.coordinator.prepared_run)

    def test_no_driver_mode_hides_the_driver_mapping_tab(self):
        self._silence_dialogs()
        window = self._window()
        index = window._driver_mapping_tab_index
        visible_titles = lambda: [
            window.tab_widget.tabText(position)
            for position in range(window.tab_widget.count())
            if window.tab_widget.isTabVisible(position)
        ]

        window._enter_test_mode(True)
        self.assertTrue(window.tab_widget.isTabVisible(index))
        self.assertIn("驱动映射", visible_titles())

        window._enter_test_mode(False)
        self.assertFalse(window.tab_widget.isTabVisible(index))
        # 页面实例保留并继续绑定 controller，切回有驱放模式时不需要重建窗口。
        self.assertIn("driver_mapping", window.pages)
        self.assertNotIn("驱动映射", visible_titles())
        self.assertIn("线损测量", visible_titles())
        self.assertIn("功放测试", visible_titles())

    def test_driver_mapping_load_button_routes_to_the_stage_result_selector(self):
        from application.ports.stage_result_repository import MeasurementStage

        self._silence_dialogs()
        window = self._window()
        with patch(
            "presentation.qt.stage_result_selection.choose_stage_result",
            return_value=None,
        ) as chooser:
            window.driver_mapping_page.load_data_btn.click()
            self.app.processEvents()

        chooser.assert_called_once()
        self.assertIs(chooser.call_args.args[0], window)
        self.assertEqual(
            chooser.call_args.kwargs["stage"], MeasurementStage.CABLE_LOSS
        )
        self.assertEqual(
            chooser.call_args.kwargs["directory"],
            self.paths.cable_loss_results_dir,
        )
        self.assertIsNone(window.driver_mapping_page.cable_loss_selection)

    def test_driver_mapping_accepts_an_existing_cable_loss_stage_file(self):
        """真实阶段文件经窗口加载后落到页面：来源文件名与测量时间可见。"""
        from application.dto import (
            CableLossMeasurementResult,
            CableLossRow,
            generate_measurement_id,
        )
        from application.ports.stage_result_repository import MeasurementStage
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        self._silence_dialogs()
        result = CableLossMeasurementResult(
            run_id="run-driver-mapping",
            measurement_id=generate_measurement_id(),
            points=(
                CableLossRow(frequency_ghz="3.5", cable_losses={"cable1": 1.25}),
            ),
        )
        reference = FileStageResultRepository(paths=self.paths).save(
            MeasurementStage.CABLE_LOSS, result
        )
        window = self._window()

        with patch(
            "presentation.qt.stage_result_selection.QFileDialog.getOpenFileName",
            return_value=(str(reference.path), "JSON 文件 (*.json)"),
        ):
            window._load_driver_mapping_cable_loss()

        page = window.driver_mapping_page
        selection = page.cable_loss_selection
        self.assertIsNotNone(selection)
        self.assertEqual(selection.filename, reference.path.name)
        self.assertEqual(selection.created_at, result.created_at)
        self.assertIn(reference.path.name, page.load_data_btn.toolTip())
        self.assertIn(result.created_at, page.load_data_btn.toolTip())

    def test_driver_mapping_start_without_a_chosen_cable_loss_never_starts(self):
        self._silence_dialogs()
        window = self._window()
        page = window.driver_mapping_page
        errors = []
        page._error_callback = errors.append

        page.start_measurement()

        self.assertEqual(errors, ["请先加载驱动映射使用的线损测量结果"])
        self.assertFalse(window.measurement_controller.state.is_active)
        self.assertIsNone(page.cable_loss_selection)

    def test_amplifier_load_dialog_routes_each_choice_to_the_stage_result_selector(self):
        from application.ports.stage_result_repository import MeasurementStage

        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(True)
        window.amplifier_page.on_activated()
        with patch(
            "presentation.qt.stage_result_selection.choose_stage_result",
            return_value=None,
        ) as chooser, patch(
            "presentation.qt.amplifier_page.choose_load_target",
            side_effect=["cable_loss", "driver_mapping"],
        ) as dialog:
            window.amplifier_page.load_data_btn.click()
            window.amplifier_page.load_data_btn.click()
            self.app.processEvents()

        self.assertEqual(dialog.call_count, 2)
        self.assertEqual(chooser.call_count, 2)
        first, second = chooser.call_args_list
        self.assertIs(first.args[0], window)
        self.assertEqual(
            first.kwargs["stage"], MeasurementStage.CABLE_LOSS
        )
        self.assertEqual(
            first.kwargs["directory"], self.paths.cable_loss_results_dir
        )
        self.assertIs(second.args[0], window)
        self.assertEqual(
            second.kwargs["stage"], MeasurementStage.DRIVER_MAPPING
        )
        self.assertEqual(
            second.kwargs["directory"], self.paths.driver_mapping_results_dir
        )
        self.assertIsNone(window.amplifier_page.cable_loss_selection)
        self.assertIsNone(window.amplifier_page.driver_mapping_selection)

    def test_amplifier_accepts_existing_cable_loss_and_driver_mapping_stage_files(self):
        """真实阶段文件经窗口加载后落到页面：两个来源互不覆盖。"""
        from application.dto import (
            CableLossMeasurementResult,
            CableLossRow,
            DriverPowerMappingMeasurementResult,
            generate_measurement_id,
        )
        from application.ports.stage_result_repository import MeasurementStage
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        self._silence_dialogs()
        repository = FileStageResultRepository(paths=self.paths)
        cable_result = CableLossMeasurementResult(
            run_id="run-amplifier",
            measurement_id=generate_measurement_id(),
            points=(
                CableLossRow(frequency_ghz="3.5", cable_losses={"cable1": 1.25}),
            ),
        )
        cable_reference = repository.save(MeasurementStage.CABLE_LOSS, cable_result)
        driver_result = DriverPowerMappingMeasurementResult(
            run_id="run-amplifier",
            measurement_id=generate_measurement_id(),
        )
        driver_reference = repository.save(
            MeasurementStage.DRIVER_MAPPING, driver_result
        )
        window = self._window()
        # 驱动模式决定“加载数据”里要不要列出驱放一项；先把窗口切到该模式。
        window._enter_test_mode(True)

        with patch(
            "presentation.qt.stage_result_selection.QFileDialog.getOpenFileName",
            side_effect=[
                (str(cable_reference.path), "JSON 文件 (*.json)"),
                (str(driver_reference.path), "JSON 文件 (*.json)"),
            ],
        ):
            window._load_amplifier_cable_loss()
            window._load_amplifier_driver_mapping()

        page = window.amplifier_page
        self.assertEqual(page.cable_loss_selection.filename, cable_reference.path.name)
        self.assertEqual(
            page.cable_loss_selection.created_at, cable_result.created_at
        )
        self.assertEqual(
            page.driver_mapping_selection.filename, driver_reference.path.name
        )
        self.assertEqual(
            page.driver_mapping_selection.created_at, driver_result.created_at
        )
        self.assertIn(cable_reference.path.name, page.load_data_btn.toolTip())
        self.assertIn(
            driver_reference.path.name, page.load_data_btn.toolTip()
        )

    def test_imported_calibrations_complete_current_run_manifest(self):
        """当前运行导入的两种上游结果各自登记一次，阶段条和按钮同步完成态。"""
        from application.dto import (
            CableLossMeasurementResult,
            CableLossRow,
            DriverPowerMappingMeasurementResult,
            DriverMappingRawPoint,
            DriverMappingTargetPoint,
            generate_measurement_id,
        )
        from application.ports.stage_result_repository import MeasurementStage
        from domain.run.models import STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )
        from presentation.qt.measurement_stage import StageState

        self._silence_dialogs()
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)),
            encoding="utf-8",
        )
        window = self._window()
        window._enter_test_mode(True)
        prepared = self._prepare_and_commit(window)
        stage_results = FileStageResultRepository(paths=self.paths)
        cable_result = CableLossMeasurementResult(
            run_id="source-run",
            measurement_id=generate_measurement_id(),
            points=(
                CableLossRow(
                    frequency_ghz="2.4",
                    cable_losses={
                        "cable1": 0.1,
                        "cable2": 0.2,
                        "cable3": 0.3,
                        "cable4": 0.4,
                    },
                ),
            ),
        )
        cable_reference = stage_results.save(
            MeasurementStage.CABLE_LOSS, cable_result
        )
        mapping_result = DriverPowerMappingMeasurementResult(
            run_id="source-run",
            measurement_id=generate_measurement_id(),
            raw_points=tuple(
                DriverMappingRawPoint(
                    frequency_ghz="2.4",
                    source_power_dbm=float(power),
                    driver_output_power_dbm=float(power),
                )
                for power in range(-10, 1)
            ),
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
        mapping_reference = stage_results.save(
            MeasurementStage.DRIVER_MAPPING, mapping_result
        )

        with patch(
            "presentation.qt.stage_result_selection.QFileDialog.getOpenFileName",
            side_effect=[
                (str(cable_reference.path), "JSON 文件 (*.json)"),
                (str(mapping_reference.path), "JSON 文件 (*.json)"),
            ],
        ):
            window._load_amplifier_cable_loss()
            window._load_amplifier_driver_mapping()

        manifest = prepared.run_repository.load_manifest(prepared.run_id)
        self.assertEqual(
            manifest.stage(STAGE_CABLE_LOSS).status.value, "completed"
        )
        self.assertEqual(
            manifest.stage(STAGE_DRIVER_MAPPING).status.value, "completed"
        )
        for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING):
            record = manifest.stage(stage)
            pointer = prepared.run_repository.read_run_json(
                prepared.run_id, record.result
            )
            self.assertEqual(pointer["schema"], "pa_auto_test.stage_result_reference")
        self.assertEqual(
            window.measurement_workspace.rail.state_for("cable_loss"),
            StageState.COMPLETED,
        )
        self.assertEqual(
            window.measurement_workspace.rail.state_for("driver_mapping"),
            StageState.COMPLETED,
        )
        self.assertTrue(
            window.amplifier_page.quick_controls.action_button("startMeasurement").isEnabled()
        )

    def test_amplifier_start_without_chosen_inputs_never_starts(self):
        self._silence_dialogs()
        window = self._window()
        page = window.amplifier_page
        errors = []
        page._error_callback = errors.append

        page.start_measurement()

        self.assertTrue(errors)
        self.assertIn("请先加载主功放使用的", errors[0])
        self.assertFalse(window.measurement_controller.state.is_active)
        self.assertIsNone(page.cable_loss_selection)

    def test_configuration_page_hides_the_status_panel(self):
        """测试配置页只做配置与连接：运行状态不出现，切页后挂回测量页左栏。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(True)

        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertTrue(window.status_panel.isHidden())

        # 面板隐藏期间仍是全部消息的接收方：配置页的消息不会因为看不见而丢。
        window.add_log_message("配置页日志")
        self.assertIn("配置页日志", window.status_panel.messages())

        cable_loss = window.pages["cable_loss"]
        window.tab_widget.setCurrentIndex(window.tab_widget.indexOf(cable_loss))
        self.assertFalse(window.status_panel.isHidden())
        self.assertIs(window.status_panel.parentWidget(), cable_loss.status_slot)

        window.tab_widget.setCurrentIndex(window.tab_widget.indexOf(window.test_config_page))
        self.assertTrue(window.status_panel.isHidden())

    def test_status_panel_follows_the_active_measurement_page(self):
        """三个测量页共用同一份状态面板：切页时移入新页左栏，消息历史不丢。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(True)

        window.tab_widget.setCurrentIndex(
            window.tab_widget.indexOf(window.cable_loss_page)
        )
        window.add_log_message("线损页日志")
        window.tab_widget.setCurrentIndex(
            window.tab_widget.indexOf(window.amplifier_page)
        )

        self.assertFalse(window.status_panel.isHidden())
        self.assertIs(window.status_panel.parentWidget(), window.amplifier_page.status_slot)
        self.assertIn("线损页日志", window.status_panel.messages())
        self.assertEqual(window.pages["cable_loss"].status_slot.layout().count(), 0)

    def test_config_page_save_signal_writes_the_official_configuration(self):
        self._silence_dialogs()
        window = self._window()
        self.config_path.unlink()

        window.save_config()

        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertIn("test_plan", saved)
        self.assertIn("run_mapping", saved)
        self.assertIn("test_plan", window.config)

    def test_power_configuration_page_is_a_full_screen_step_in_the_shared_editor(self):
        self._silence_dialogs()
        window = self._window()

        self.assertIs(window.power_page, window.configuration_editor.power_page)
        self.assertNotIn(window.power_page, [
            window.tab_widget.widget(index)
            for index in range(window.tab_widget.count())
        ])
        self.assertNotIn("power_configuration", window.pages)
        self.assertEqual(
            window.configuration_editor.pages(),
            [window.test_config_page, window.power_page],
        )
        self.assertIs(
            window.power_page.parent(),
            window.view_stack,
            "电源配置页挂在整屏页面堆栈里",
        )

    def test_unsaved_power_edit_survives_step_switching_and_saves_once(self):
        """电源页与工作区往返不丢未保存修改；一次保存把整份草稿写入同一文件。"""
        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        window._open_test_configuration_page()
        window.power_page.finish_card_morph()
        channel = window.power_page.power_config_widgets["DP8B1519"]["channels"]["CH1"]
        channel["voltage"].setValue(7.5)
        self.assertTrue(window.configuration_editor.is_dirty())

        window.power_page.next_btn.click()
        self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertEqual(
            window.power_page.power_config_widgets["DP8B1519"]["channels"]["CH1"][
                "voltage"
            ].value(),
            7.5,
        )

        window.save_config()

        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"][
                "voltage"
            ]["value"],
            7.5,
        )
        self.assertFalse(window.configuration_editor.is_dirty())

    def test_applying_devices_refreshes_the_power_page_options(self):
        """绑定回写刷新电源页；首次进入电源页也不能把新绑定退回旧配置。

        回归：排布三台电源后点击“下一步”，首次进入的字段重置曾经用页面里尚未更新
        的配置副本重建绑定，结果只剩保存配置里的那一台。
        """
        from application.device_binding import ApplyDeviceSelectionRequest

        self._silence_dialogs()
        window = self._window()
        supplies = (
            ("DP8B1519", "DP8B214901519"),
            ("DP8B0885", "DP8B174400885"),
            ("DP8B1234", "DP8B174401234"),
        )

        result = window.test_config_page.apply_device_selection(
            ApplyDeviceSelectionRequest.from_assignments(
                [
                    {
                        "role": "power_supply",
                        "supply_id": supply_id,
                        "address": f"TCPIP0::192.168.1.{index}::inst0::INSTR",
                        "vendor": "RIGOL TECHNOLOGIES",
                        "model": "DP832A",
                        "full_code": full_code,
                        "device_key": f"rigol technologies:{full_code.casefold()}",
                    }
                    for index, (supply_id, full_code) in enumerate(supplies, 1)
                ]
            )
        )

        self.assertTrue(result.ok)
        expected = [supply_id for supply_id, _full_code in supplies]
        self.assertEqual(window.power_page.get_enabled_power_supplies(), expected)
        for supply_id in expected:
            self.assertIn(supply_id, window.power_page.power_config_widgets)

        window.power_page.enter()
        window.power_page.set_rack_slots(
            {supply_id: index for index, supply_id in enumerate(expected)}
        )

        self.assertEqual(
            [cell.supply_id for cell in window.power_page.card_wall.cards()],
            expected,
        )

    def test_rebinding_power_supplies_keeps_unsaved_power_edits(self):
        """绑定回写是派生刷新：仍有效的未保存通道/计划/漏极编辑必须保留。

        设备选择是整批替换（``6b7213ab``）：新绑定是本次电源集合的权威来源，未重新
        选择的电源连同其卡片一起离开页面。这里同时锁住两条结论——仍被选择的电源保住
        未提交编辑，失去绑定的电源不再有卡片，而它的计划/漏极引用留在文档里交给正式
        校验报告，绝不静默改写。
        """
        from application.device_binding import ApplyDeviceSelectionRequest

        self._silence_dialogs()
        window = self._window()
        window._enter_test_mode(False)
        power = window.power_page
        power.power_config_widgets["DP8B1519"]["channels"]["CH1"]["voltage"].setValue(
            7.5
        )
        power.power_config_widgets["DP8B1519"]["channels"]["CH1"][
            "current_protection_enabled"
        ].setChecked(True)
        power.power_config_widgets["DP8B1519"]["channels"]["CH1"][
            "power_on_delay"
        ].setValue(1.5)
        expected_plan = power.dut_power_plan_editor.read_plan()
        expected_drain = power.read_drain_channels()
        self.assertTrue(window.configuration_editor.is_dirty())

        window.test_config_page.apply_device_selection(
            ApplyDeviceSelectionRequest.from_assignments(
                [
                    {
                        "role": "power_supply",
                        "supply_id": "DP8B1519",
                        "address": "TCPIP0::192.168.1.102::inst0::INSTR",
                        "vendor": "RIGOL TECHNOLOGIES",
                        "model": "DP832A",
                        "full_code": "DP8B214901519",
                        "device_key": "rigol technologies:dp8b214901519",
                    },
                    {
                        "role": "power_supply",
                        "supply_id": "DP8B0885",
                        "address": "TCPIP0::192.168.1.108::inst0::INSTR",
                        "vendor": "RIGOL TECHNOLOGIES",
                        "model": "DP832A",
                        "full_code": "DP8B174400885",
                        "device_key": "rigol technologies:dp8b174400885",
                    },
                ]
            )
        )

        channel = power.power_config_widgets["DP8B1519"]["channels"]["CH1"]
        self.assertEqual(channel["voltage"].value(), 7.5)
        self.assertTrue(channel["current_protection_enabled"].isChecked())
        self.assertEqual(power.dut_power_plan_editor.read_plan(), expected_plan)
        self.assertEqual(power.read_drain_channels(), expected_drain)
        self.assertEqual(
            power.power_config_widgets["DP8B1519"]["channels"]["CH1"][
                "power_on_delay"
            ].value(),
            1.5,
            "绑定回写不能把卡面尚未提交的通道间隔覆盖掉",
        )
        self.assertEqual(
            power.get_enabled_power_supplies(), ["DP8B1519", "DP8B0885"]
        )
        power.power_config_widgets["DP8B0885"]["channels"]["CH1"][
            "voltage"
        ].setValue(12.5)
        self.assertTrue(
            window.configuration_editor.is_dirty(),
            "新绑定电源的卡面参数同样是未提交编辑",
        )

        # 旧电源失去绑定：整批替换把它的卡片移出页面，未提交的计划/漏极引用留在文档里
        # 交给正式校验报告，而不是静默改指另一台或悄悄消失。
        window.test_config_page.apply_device_selection(
            ApplyDeviceSelectionRequest.from_assignments(
                [
                    {
                        "role": "power_supply",
                        "supply_id": "DP8B0885",
                        "address": "TCPIP0::192.168.1.108::inst0::INSTR",
                        "vendor": "RIGOL TECHNOLOGIES",
                        "model": "DP832A",
                        "full_code": "DP8B174400885",
                        "device_key": "rigol technologies:dp8b174400885",
                    }
                ]
            )
        )
        self.assertEqual(
            set(power.power_config_widgets),
            {"DP8B0885"},
            "未重新选择的电源连同卡片一起离开页面，不再残留模拟扫描的旧条目",
        )
        self.assertEqual(power.get_enabled_power_supplies(), ["DP8B0885"])
        channel = power.power_config_widgets["DP8B0885"]["channels"]["CH1"]
        self.assertEqual(
            channel["voltage"].value(),
            12.5,
            "仍被绑定的电源不能因为整批替换丢掉卡面未提交的参数",
        )
        self.assertIn(
            ("DP8B1519", "CH1"),
            power.dut_power_plan_editor.routes(),
            "失去绑定的电源路由仍留在计划里，交给校验报告",
        )
        self.assertEqual(
            power.read_drain_channels(),
            expected_drain,
            "失去绑定的漏极引用同样保留，交给校验报告",
        )
        self.assertEqual(
            list(power.build_config()["instruments"]["power_supplies"]),
            ["DP8B0885"],
            "写回文档只含本次绑定的电源",
        )
        failures = []
        power.validation_failed.connect(failures.append)

        self.assertFalse(power.validate())
        self.assertIn("上电顺序引用了不存在的电源", "；".join(failures))

    def test_driver_mode_switch_updates_both_configuration_pages(self):
        self._silence_dialogs()
        window = self._window()

        window._enter_test_mode(False)
        self.assertFalse(window.test_config_page.driver_mode_requested())
        self.assertFalse(window.power_page.driver_power_plan_editor.is_active)

        window._enter_test_mode(True)
        self.assertTrue(window.test_config_page.driver_mode_requested())
        self.assertTrue(window.power_page.driver_power_plan_editor.is_active)

    def test_create_run_freezes_the_run_and_updates_the_page(self):
        self._silence_dialogs()
        window = self._window()

        prepared = self._prepare_and_commit(window)

        self.assertIsNotNone(prepared)
        self.assertIs(window.prepared_run, prepared)
        self.assertTrue(prepared.run_directory.is_dir())
        self.assertEqual(
            window.test_config_page.run_status_label.text(), "当前执行会话已就绪"
        )
        # 创建运行只冻结参数：接线不再是配置字段，冻结快照与保存的配置里都没有它。
        frozen = json.loads(prepared.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("wiring", frozen["run_mapping"])
        self.assertNotIn("wiring", window.config)

    def test_run_switch_keeps_the_current_run_when_the_old_port_cannot_be_released(self):
        dialogs = self._silence_dialogs()
        window = self._window()

        class _FailingPort:
            def __init__(self):
                self.close_calls = 0

            def close_all(self, *, close_rf=False):
                self.close_calls += 1
                return [RuntimeError("RF 未确认关闭")]

        port = _FailingPort()
        window.coordinator.instrument_ctrl = port
        self.addCleanup(self._release_test_ports, window.coordinator)

        prepared = window.coordinator.prepare_pending_run()

        self.assertIsNone(prepared)
        self.assertIsNone(window.prepared_run)
        self.assertEqual(port.close_calls, 1)
        self.assertTrue(window.coordinator.has_unreleased_ports())
        self.assertIs(window.coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertIn("仪器清理未完成", window.test_config_page.run_status_label.text())
        dialogs["warning"].assert_called_once()

    def test_measurement_start_is_blocked_until_a_port_is_connected(self):
        dialogs = self._silence_dialogs()
        window = self._window()

        # 没有运行、也没有端口时，页面拿不到运行契约，且失败必须可见。
        self.assertIsNone(window.coordinator.resolve_measurement_run())
        self.assertFalse(window.coordinator.amplifier_driver_mode())
        dialogs["critical"].assert_called_once()

        class _Port:
            def close_all(self, *, close_rf=False):
                return []

        window.coordinator.prepare_pending_run()

        # 已冻结待提交运行但还没有提交端口：仍然拒绝开始测量。
        self.assertIsNone(window.prepared_run)
        self.assertIsNone(window.coordinator.resolve_measurement_run())

        self.assertTrue(window.coordinator.commit_finalization(_Port()))
        self.assertIs(
            window.coordinator.resolve_measurement_run(), window.prepared_run
        )


@unittest.skipUnless(gui_dependencies_available(), "当前环境缺少完整 GUI 依赖")
class MainWindowMigrationResidueFlowTests(unittest.TestCase):
    """步骤 12：驱动模式说明刷新在真实窗口里的行为。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = _shared_application()

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.paths = PathService(self.root)
        self.paths.config_file.write_text(
            json.dumps(_fully_valid_gui_config()), encoding="utf-8"
        )
        from PySide6.QtWidgets import QMessageBox

        for name in ("critical", "warning", "information"):
            patcher = patch(f"presentation.qt.main_window.QMessageBox.{name}")
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch(
            "presentation.qt.main_window.QMessageBox.question",
            return_value=QMessageBox.Yes,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _window(self):
        from presentation.qt.main_window import MainWindow

        window = MainWindow(paths=self.paths)
        self.addCleanup(_destroy_window, window)
        return window


if __name__ == "__main__":
    unittest.main()
