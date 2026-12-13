"""真实窗口进入仿真运行并走正式测量链路。

本模块用真实主窗口、真实配置页、真实 ``MeasurementController``、真实用例/服务/
阶段仓库跑完整三段。仿真数据根在临时目录下，仓库跟踪的 ``mock_data`` 仍是读数来源；
真实 ``runs/`` 与 ``test_results/`` 不得出现。

覆盖两类断言：

1. 仿真运行走正式分支：真实运行 ID、接线确认、正式进度/归档文案、校准摘要与
   仿真作用域结果目录，页面不再有“模拟数据仅展示”这类旧回放文案；
2. 每阶段完成后，窗口按结果自带的 ``archive_path`` 从仿真作用域结果查询回填
   下游页面的校准来源；用户手动选择的另一份结果不会被覆盖。

停顿由假时钟消除（只替换 ``simulation_sleep_fn``），事件顺序、进度分母、结果计算
与归档全部保持生产行为。
"""

import gc
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QDialog

from infrastructure.filesystem.paths import MockDataPathService, PathService
from infrastructure.persistence.configuration_snapshot_repository import (
    FileConfigurationSnapshotRepository,
)
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.cable_loss_page import CableLossPage
from presentation.qt.measurement_stage import MEASUREMENT_STAGES
from presentation.qt.measurement_state import MeasurementStatus
from presentation.qt.quick.host import QuickHost
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import click_stage, stage_button
from tests.ui.test_gui_import import gui_dependencies_available

PROJECT_ROOT = Path(__file__).parents[2]
MOCK_CONFIG = PROJECT_ROOT / "config.mock.json"
EXPECTED_FREQUENCIES = [round(1.0 + index * 0.1, 1) for index in range(11)]

# 仿真运行不得触达的真机入口；端口/阶段结算属于协调器的正常生命周期，不能禁止。
FORBIDDEN_CALLS = (
    "app.gui_runtime.connect_instruments",
    "instrument.measurement_factory.create_measurement_port",
)

_APPLICATION = None


def _shared_application():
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
    from tests.support.qt_cleanup import destroy_widgets

    destroy_widgets(window)
    gc.collect()


class _Dialog:
    """固定返回值的接线确认替身；``exec()`` 立即返回，不进入嵌套事件循环。"""

    def __init__(self, result=QDialog.Accepted):
        self._result = result

    def exec(self):
        return self._result


@unittest.skipUnless(gui_dependencies_available(), "当前环境缺少完整 GUI 依赖")
class SimulatedRunLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = _shared_application()

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.paths = PathService(self.root)
        self.document = json.loads(MOCK_CONFIG.read_text(encoding="utf-8-sig"))
        self.paths.config_file.write_text(
            json.dumps(self.document), encoding="utf-8"
        )
        self.repository = FileConfigurationSnapshotRepository(paths=self.paths)
        self.mock_snapshot = self.repository.save("Mock", self.document)
        self.normal_snapshot = self.repository.save("普通配置", self.document)
        # 真实结果根的哨兵：仿真运行即使写入同长度内容，也会让内容指纹变化。
        self.real_results_sentinel = self.root / "test_results" / "sentinel.txt"
        self.real_results_sentinel.parent.mkdir(parents=True, exist_ok=True)
        self.real_results_sentinel.write_text(
            "simulated runs must not touch the real results root", encoding="utf-8"
        )

        for name in ("critical", "warning", "information"):
            patcher = patch(f"presentation.qt.main_window.QMessageBox.{name}")
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch(
            "presentation.qt.main_window.QMessageBox.question",
            return_value=None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # 假时钟：只去掉仿真快放的等待，保留事件顺序与进度分母。
        self.sleep_scales = []
        self.point_delay = 0
        patcher = patch(
            "presentation.qt.measurement_worker_factories.simulation_sleep_fn",
            side_effect=self._fake_sleep_fn,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # 报告图表渲染已由 analysis 的真实渲染用例覆盖；这里只验证“阶段目录里的
        # CSV/报告可见”，用空图集替换图表渲染以免把渲染开销带进窗口级用例。
        patcher = patch(
            "infrastructure.persistence.stage_artifact_repository."
            "_default_report_plots",
            return_value=({}, ()),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        for target in FORBIDDEN_CALLS:
            patcher = patch(
                target,
                side_effect=AssertionError(f"仿真运行不得调用 {target}"),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_sleep_fn(self, time_scale):
        self.sleep_scales.append(time_scale)
        if self.point_delay:
            return lambda _seconds: time.sleep(self.point_delay)
        return lambda _seconds: None

    def _window(self):
        from presentation.qt.main_window import MainWindow

        window = MainWindow(paths=self.paths)
        window._confirm_exit = lambda: True
        self.addCleanup(_destroy_window, window)
        # Mock 场景/正式结果仍读仓库跟踪的数据包；仿真数据根由窗口的临时根派生。
        window.coordinator._mock_paths = MockDataPathService(PROJECT_ROOT)
        # 驱动映射页的启动确认改为与独立 QML 相同的异步接线浮层：用真实 QDialog
        # 承载返回信号；主功放页仍在 E7 之前走同步 exec 替身。
        window.driver_mapping_page._connection_dialog_factory = (
            lambda _kind, parent: QDialog(parent)
        )
        window.amplifier_page._connection_dialog_factory = lambda _kind, _parent: _Dialog()
        return window

    def _load_snapshot(self, window, snapshot):
        with patch(
            "presentation.qt.configuration_snapshot_actions."
            "choose_configuration_snapshot",
            return_value=snapshot,
        ):
            window.load_configuration_from_welcome()

    def _pump_until(self, predicate, timeout=60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        self.app.processEvents()
        return bool(predicate())

    def _wait_for_status(self, window, status, timeout=60.0):
        controller = window.measurement_controller
        reached = self._pump_until(
            lambda: controller.state.status is status
            and controller.current_worker is None,
            timeout,
        )
        self.assertTrue(
            reached,
            f"测量未到达 {status}；当前状态 {controller.state.status}",
        )

    def _wiring_dialog(self, window, path):
        page = window.cable_loss_page

        def visible():
            pending = page._pending_wiring
            return pending is not None and pending.dialog is not None and pending.dialog.isVisible()

        self.assertTrue(self._pump_until(visible, timeout=20))
        dialog = page._pending_wiring.dialog
        self.assertIn(f"路径 {path}", dialog.windowTitle())
        return dialog

    def _complete_cable_wiring(self, window):
        page = window.cable_loss_page
        click_quick_control(page.quick_controls, "startCableLoss")
        first = self._wiring_dialog(window, 1)
        self.assertIsNone(window.measurement_controller.current_worker)
        click_quick_control(first.findChild(QuickHost), "acceptWiring")
        second = self._wiring_dialog(window, 2)
        self.assertIs(window.measurement_controller.state.status, MeasurementStatus.WAITING_FOR_CONTINUE)
        self.assertEqual(page.point_count(), len(EXPECTED_FREQUENCIES))
        self.assertEqual(page._plot_series()["cable3"], ([], []))
        click_quick_control(second.findChild(QuickHost), "acceptWiring")

    @staticmethod
    def _displayed_cable_curves(page):
        return tuple(
            (list(axis.lines[0].get_xdata()), list(axis.lines[0].get_ydata()))
            for axis in page.cable_loss_plot.figure.axes
        )

    def _observe_cable_run(self, *, drop_path2_point=False):
        before_result = []
        received = {}

        def capture_before_backfill(page, reference):
            if reference.kind is page._archival_kind and not before_result:
                page.cable_loss_plot.flush_pending()
                before_result.append(self._displayed_cable_curves(page))
            return CableLossPage.show_result(page, reference)

        def receive(page, data):
            losses = data.get("cable_losses", {})
            if drop_path2_point and not page._suspend_stage_summary and (
                float(data["frequency"]) == EXPECTED_FREQUENCIES[-1] and "cable4" in losses
            ):
                return
            return CableLossPage.update_realtime(page, data)

        # The page binds its slots during construction. Keep the original class methods
        # restored before dispatch, so the probes can delegate without recursion.
        with patch.object(CableLossPage, "show_result", capture_before_backfill), patch.object(
            CableLossPage, "update_realtime", receive,
        ):
            window = self._window()

        def record(data):
            if "cable_losses" in data:
                received.setdefault(float(data["frequency"]), {}).update(data["cable_losses"])

        window.measurement_controller.signals.data_update.connect(record)
        return window, received, before_result

    def _assert_cable_curves(self, curves, saved):
        self.assertEqual(len(curves), 4)
        for index, (xs, ys) in enumerate(curves, 1):
            self.assertEqual(xs, EXPECTED_FREQUENCIES)
            self.assertEqual(ys, [saved[str(x)][f"cable{index}"] for x in xs])

    def test_realtime_probe_detects_a_point_hidden_by_formal_result_backfill(self):
        window, received, before_result = self._observe_cable_run(drop_path2_point=True)
        window.show()
        self._load_snapshot(window, self.mock_snapshot)
        window._finalize_run()
        self._complete_cable_wiring(window)
        self._wait_for_status(window, MeasurementStatus.COMPLETED)
        path = window.driver_mapping_page.cable_loss_selection.path
        saved = json.loads(Path(path).read_text(encoding="utf-8"))["cable_losses"]
        self.assertIn("cable4", received[EXPECTED_FREQUENCIES[-1]])
        self.assertEqual(before_result[0][3][0], EXPECTED_FREQUENCIES[:-1])
        self._assert_cable_curves(self._displayed_cable_curves(window.cable_loss_page), saved)

    def test_page_close_stops_waiting_simulation_worker(self):
        window = self._window()
        window.show()
        self._load_snapshot(window, self.mock_snapshot)
        window._finalize_run()
        page = window.cable_loss_page
        click_quick_control(page.quick_controls, "startCableLoss")
        first = self._wiring_dialog(window, 1)
        click_quick_control(first.findChild(QuickHost), "acceptWiring")
        self._wiring_dialog(window, 2)
        page.close()
        self._wait_for_status(window, MeasurementStatus.CANCELLED, timeout=5)

    def test_cable_wiring_cancel_and_stop_keep_partial_points(self):
        window = self._window()
        window.show()
        self._load_snapshot(window, self.mock_snapshot)
        window._finalize_run()
        self.app.processEvents()
        page = window.cable_loss_page
        controller = window.measurement_controller

        click_quick_control(page.quick_controls, "startCableLoss")
        first = self._wiring_dialog(window, 1)
        click_quick_control(first.findChild(QuickHost), "rejectWiring")
        self.assertIsNone(controller.current_worker)
        self.assertEqual(page.point_count(), 0)

        click_quick_control(page.quick_controls, "startCableLoss")
        first = self._wiring_dialog(window, 1)
        click_quick_control(first.findChild(QuickHost), "acceptWiring")
        second = self._wiring_dialog(window, 2)
        second.close()
        self._wait_for_status(window, MeasurementStatus.CANCELLED)
        self.assertEqual(page.point_count(), len(EXPECTED_FREQUENCIES))
        self.assertEqual(list(page.cable_loss_plot.ax1.lines[0].get_xdata()), EXPECTED_FREQUENCIES)
        self.assertEqual(page._plot_series()["cable4"], ([], []))
        self.assertIsNone(window.driver_mapping_page.cable_loss_selection)

    def test_cable_stop_button_interrupts_a_running_scan(self):
        self.point_delay = 0.12
        window = self._window()
        window.show()
        self._load_snapshot(window, self.mock_snapshot)
        window._finalize_run()
        page = window.cable_loss_page
        self.app.processEvents()
        click_quick_control(page.quick_controls, "startCableLoss")
        first = self._wiring_dialog(window, 1)
        click_quick_control(first.findChild(QuickHost), "acceptWiring")
        self.assertTrue(self._pump_until(lambda: page.point_count() > 0, timeout=10))
        self.assertIs(window.measurement_controller.state.status, MeasurementStatus.RUNNING)
        started = time.monotonic()
        click_quick_control(page.quick_controls, "stopCableLoss")
        self._wait_for_status(window, MeasurementStatus.CANCELLED, timeout=5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertLess(page.point_count(), len(EXPECTED_FREQUENCIES))
        self.assertEqual(len(page.cable_loss_plot.ax1.lines[0].get_xdata()), page.point_count())

    def test_simulated_run_uses_the_formal_pages_and_backfills_calibration(self):
        window, received, before_result = self._observe_cable_run()
        self._load_snapshot(window, self.mock_snapshot)
        coordinator = window.coordinator

        self.assertTrue(coordinator.is_mock_mode())
        self.assertEqual(coordinator.mock_configuration_name(), "Mock")
        self.assertEqual(window.mode_badge.text(), "仿真运行")
        self.assertIsNone(coordinator.prepared_run)
        config_before = self.paths.config_file.read_bytes()
        # 命名配置快照本身写在真实结果根的 configurations/ 下；它是测试装置，不是
        # 仿真链路的产物。进入前记录指纹，运行前后必须完全一致。
        real_results_before = _tree_snapshot(self.root / "test_results")

        with patch(
            "app.gui_runtime.connect_instruments",
            side_effect=AssertionError("仿真运行不得打开 VISA"),
        ) as visa:
            window.show()
            self.app.processEvents()
            self.assertTrue(window.power_page.read_only_reason)
            click_quick_control(window.test_config_page.findChild(QuickHost), "configurationFinalize")
            visa.assert_not_called()

        self.assertTrue(coordinator.is_simulated_run_active())
        self.assertIs(coordinator.state, RunFlowState.CONNECTED)
        run = coordinator.prepared_run
        self.assertIsNotNone(run)
        simulation_root = (self.root / "temp" / "simulation_runs").resolve()
        self.assertTrue(
            Path(run.run_directory).resolve().is_relative_to(simulation_root / "runs"),
            f"运行目录 {run.run_directory} 不在 {simulation_root / 'runs'} 下",
        )
        self.assertTrue(
            Path(coordinator.current_result_paths().test_results_dir)
            .resolve()
            .is_relative_to(simulation_root)
        )
        self.assertIn("仿真运行", coordinator.run_status_text())
        self.assertIn("不连接真实仪器", coordinator.run_status_text())
        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        self.assertEqual(window.mode_badge.text(), "仿真运行")
        self.assertTrue(coordinator.measurement_session_ready())
        window.show()
        window.measurement_workspace.set_animations_enabled(False)
        self.app.processEvents()
        rail = window.measurement_workspace.stage_rail()
        self.assertFalse(rail.grabFramebuffer().isNull())
        # 仿真配置只读：进入运行不重写 config.json。
        self.assertEqual(self.paths.config_file.read_bytes(), config_before)

        # -- 线损：真实运行 ID、正式运行控制台与归档文案 -----------------------
        window.cable_loss_page.on_activated()
        self.assertEqual(
            display_run_id(window.cable_loss_page), str(run.run_id)
        )
        self._complete_cable_wiring(window)
        self._wait_for_status(window, MeasurementStatus.COMPLETED)
        self.assertEqual(window.cable_loss_page.point_count(), 11)
        cable_button = stage_button(rail, "cable_loss")
        self.assertEqual(cable_button.property("displayState"), "completed")
        self.assertEqual(cable_button.findChild(QObject, "stageDetail").property("text"), "11 频点")
        logs = "\n".join(window.status_panel.messages())
        self.assertIn("线损阶段结果已自动归档", logs)
        self.assertNotIn("仅展示", logs)
        self.assertNotIn("模拟回放", logs)
        self.assertNotIn("[归档错误]", logs)

        stage_dir = Path(coordinator.current_result_paths().cable_loss_results_dir)
        cable_selection = window.driver_mapping_page.cable_loss_selection
        self.assertIsNotNone(cable_selection)
        self.assertTrue(Path(cable_selection.path).is_relative_to(stage_dir))
        saved_curves = json.loads(Path(cable_selection.path).read_text(encoding="utf-8"))["cable_losses"]
        self.assertEqual(sorted(received), EXPECTED_FREQUENCIES)
        self.assertEqual(len(before_result), 1)
        for frequency, losses in received.items():
            for index in range(1, 5):
                key = f"cable{index}"
                self.assertEqual(losses[key], saved_curves[str(frequency)][key])
        self._assert_cable_curves(before_result[0], saved_curves)
        self._assert_cable_curves(self._displayed_cable_curves(window.cable_loss_page), saved_curves)
        amplifier_cable = window.amplifier_page.cable_loss_selection
        self.assertIsNotNone(amplifier_cable)
        self.assertEqual(Path(amplifier_cable.path), Path(cable_selection.path))
        self.assertIn(
            cable_selection.filename,
            window.driver_mapping_page.load_data_btn.toolTip(),
        )
        self.assertIn("阶段结果已自动归档", logs)

        # -- 驱动映射：自动回填的线损来源直接可用 ------------------------------
        click_stage(rail, "driver_mapping")
        self.assertIs(window.tab_widget.currentWidget(), window.driver_mapping_page)
        window.driver_mapping_page.start_measurement()
        wiring = window.driver_mapping_page._wiring
        self.assertIsNotNone(wiring)
        wiring.dialog.accept()
        self._wait_for_status(window, MeasurementStatus.COMPLETED)
        driver_page = window.driver_mapping_page
        self.assertEqual(driver_page.realtime_buffer.frequencies, EXPECTED_FREQUENCIES)
        self.assertIn("驱动映射阶段结果已自动归档", "\n".join(window.status_panel.messages()))
        mapping_dir = Path(
            coordinator.current_result_paths().driver_mapping_results_dir
        )
        mapping_selection = window.amplifier_page.driver_mapping_selection
        self.assertIsNotNone(mapping_selection)
        self.assertTrue(Path(mapping_selection.path).is_relative_to(mapping_dir))
        self.assertIn(
            mapping_selection.filename,
            window.amplifier_page.load_data_btn.toolTip(),
        )

        # -- 主功放：两份新校准输入都来自本次仿真运行 --------------------------
        click_stage(rail, "amplifier")
        self.assertIs(window.tab_widget.currentWidget(), window.amplifier_page)
        window.amplifier_page.start_measurement()
        self._wait_for_status(window, MeasurementStatus.COMPLETED)
        amplifier_page = window.amplifier_page
        self.assertEqual(
            amplifier_page.realtime_buffer.frequencies, EXPECTED_FREQUENCIES
        )
        # 主功放阶段结果按正式阶段记录保存；交付产物只生成在仿真阶段目录，
        # 页面不会收到运行级归档 DTO（与正式链路一致）。
        self.assertIn("主功放结果已保存", "\n".join(window.status_panel.messages()))
        amplifier_dir = Path(
            coordinator.current_result_paths().amplifier_results_dir
        )
        artifacts = list(amplifier_dir.iterdir())
        self.assertTrue(any(item.suffix == ".csv" for item in artifacts))
        self.assertTrue(
            any(item.name.endswith("_report.html") for item in artifacts)
        )
        self.assertTrue(self.sleep_scales, "仿真运行必须注入快放 sleep_fn")

        # 仿真结果与运行都在仿真根内；真实目录从未变化。
        self.assertFalse((self.root / "runs").exists())
        self.assertEqual(_tree_snapshot(self.root / "test_results"), real_results_before)
        self.assertEqual(
            self.real_results_sentinel.read_text(encoding="utf-8"),
            "simulated runs must not touch the real results root",
        )
        self.assertTrue(
            any((simulation_root / "test_results" / stage).is_dir() for stage in (
                "cable_loss",
                "driver_mapping",
                "amplifier",
            ))
        )

        # -- 返回欢迎页：仿真身份与端口一起收尾 --------------------------------
        self.assertIsNone(window._return_to_welcome())
        self.assertIs(window.view_stack.currentWidget(), window.welcome_page)
        self.assertFalse(coordinator.is_mock_mode())
        self.assertIsNone(coordinator.current_simulated_run())
        self.assertIsNone(coordinator.prepared_run)
        self.assertEqual(window.mode_badge.text(), "未选择测试模式")
        for stage in MEASUREMENT_STAGES:
            if stage.kind is None:
                continue
            button = stage_button(rail, stage.key)
            self.assertEqual(button.property("modelData").stateName, "pending")
            self.assertEqual(button.property("modelData").summary, "")

        # 再次加载普通配置：没有残留仿真身份、端口或输入来源。
        self._load_snapshot(window, self.normal_snapshot)
        self.assertFalse(coordinator.is_mock_mode())
        self.assertFalse(coordinator.measurement_session_ready())
        self.assertTrue(coordinator.run_status_text().startswith("当前执行: 未连接"))

    def test_second_simulated_run_does_not_republish_old_summaries_on_navigation(self):
        window = self._window()
        window.show()
        workspace = window.measurement_workspace
        workspace.set_animations_enabled(False)
        rail = workspace.stage_rail()
        coordinator = window.coordinator
        page = window.cable_loss_page

        self._load_snapshot(window, self.mock_snapshot)
        window._finalize_run()
        first_run = coordinator.current_run_id()
        self.assertIsNotNone(first_run)
        self.app.processEvents()
        self._complete_cable_wiring(window)
        self._wait_for_status(window, MeasurementStatus.COMPLETED)
        old_publication = page.stage_summary_publication()
        self.assertEqual(rail.summary_for("cable_loss"), "11 频点")
        old_result = window.driver_mapping_page.cable_loss_selection
        self.assertIsNotNone(old_result)
        # 功放页在第一轮未打开；模拟它在后台缓存了旧频点。
        window.amplifier_page.realtime_buffer.store({"frequency": 1.0})

        window._return_to_welcome()
        self._load_snapshot(window, self.mock_snapshot)
        window._finalize_run()
        second_run = coordinator.current_run_id()
        self.assertIsNotNone(second_run)
        self.assertNotEqual(first_run, second_run)
        self.app.processEvents()

        click_stage(rail, "amplifier")
        self.assertIs(window.tab_widget.currentWidget(), window.amplifier_page)
        self.assertEqual(rail.summary_for("amplifier"), "")
        click_stage(rail, "cable_loss")
        self.assertIs(window.tab_widget.currentWidget(), page)
        page.stage_summary_changed.emit(old_publication)
        self.assertEqual(rail.summary_for("cable_loss"), "")
        self.assertEqual(stage_button(rail, "cable_loss").property("displayState"), "pending")

        with patch(
            "presentation.qt.stage_result_selection.QFileDialog.getOpenFileName",
            return_value=(str(old_result.path), ""),
        ):
            window._load_cable_loss_result()
        self.assertEqual(rail.summary_for("cable_loss"), "11 频点")
        self.assertEqual(stage_button(rail, "cable_loss").property("displayState"), "completed")
        self.assertFalse(quick_control(page.quick_controls, "startCableLoss").isEnabled())


def _tree_snapshot(root: Path) -> dict[str, tuple]:
    """把目录树收敛为可比较的内容指纹，用于“真实结果目录前后不变”的断言。

    只比较路径与大小不足以证明目录未被改写：同长度内容替换后大小仍相同。这里对每个
    文件记录 ``("file", 大小, SHA-256)``，并显式记录目录条目，使新增/删除的空目录
    同样让快照变化；不比较修改时间，避免读取本身或文件系统时间精度影响结论。
    """
    if not root.exists():
        return {}
    entries: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            entries[relative] = ("dir",)
        elif path.is_file():
            entries[relative] = (
                "file",
                path.stat().st_size,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return entries


def display_run_id(page) -> str | None:
    """读取页面运行控制台回填的完整运行标识。"""
    return page.console.run_id_tooltip() or None


class TreeSnapshotContractTests(unittest.TestCase):
    """``_tree_snapshot`` 自身必须能发现同长度内容改写与目录增删。"""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def test_the_snapshot_changes_when_same_size_content_is_rewritten(self):
        target = self.root / "result.json"
        target.write_text("aaaa", encoding="utf-8")
        before = _tree_snapshot(self.root)
        self.assertEqual(before["result.json"][1], 4)

        target.write_text("bbbb", encoding="utf-8")
        after = _tree_snapshot(self.root)

        self.assertEqual(after["result.json"][1], 4)
        self.assertNotEqual(after, before)

    def test_the_snapshot_records_files_and_directories(self):
        (self.root / "configurations").mkdir()
        (self.root / "configurations" / "a.json").write_text("{}", encoding="utf-8")
        snapshot = _tree_snapshot(self.root)

        self.assertEqual(snapshot["configurations"], ("dir",))
        self.assertEqual(snapshot["configurations/a.json"][0], "file")
        self.assertEqual(
            snapshot["configurations/a.json"][1], 2
        )

    def test_missing_and_empty_roots_produce_the_same_snapshot(self):
        self.assertEqual(_tree_snapshot(self.root / "missing"), {})
        self.assertEqual(_tree_snapshot(self.root), {})


if __name__ == "__main__":
    unittest.main()
