import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QWidget

from presentation.qt.amplifier_page import AmplifierPage
from presentation.qt.measurement_console_model import CheckState
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_controls import MeasurementAction
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.plot_figure import compression_target_bands
from presentation.qt.realtime_buffer import AmplifierResults
from presentation.qt.stage_summary import NOT_STARTED
from presentation.qt.theme import MEASUREMENT_LEFT_PANEL_WIDTH


def _destroy_widget(widget):
    """销毁离屏顶层控件，避免 Qt 对象跨用例累积。"""
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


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
            "stopped", "error", "rejected", "state_changed", "archival",
            "recovery_progress", "thread_finished",
        ):
            setattr(self, name, Signal())


class Controller:
    def __init__(self):
        self.signals = Signals()
        self.calls = []
        self.worker = None
        self.state = type("State", (), {"kind": None, "status": MeasurementStatus.IDLE, "is_active": False})()

    @property
    def is_busy(self):
        return self.state.is_active or self.worker is not None

    def start_amplifier(self, command):
        self.calls.append(("start", command))
        return True

    def stop(self):
        self.calls.append(("stop",))
        return True


class Dialog:
    def __init__(self, result=QDialog.Accepted):
        self.result = result

    def exec(self):
        return self.result


class Plot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.updated = []
        self.frequency_selected = Signal()
        self.frequency_rows = []

    def update_plot(self, data):
        self.updated.append(data)

    def set_frequencies(self, frequencies, current_index):
        self.frequency_rows.append((tuple(frequencies), current_index))

    def set_measured_frequencies(self, frequencies, current_index):
        self.frequency_rows.append((tuple(frequencies), current_index))


class AmplifierPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.controller = Controller()
        self.run = type("PreparedRun", (), {
            "run_id": "run-amplifier", "run_repository": object(),
            "run_directory": "runs/run-amplifier",
            "hardware_connection_path": lambda self: None,
        })()
        self.logs = []
        self.errors = []
        self.dialogs = []
        self.dialog_types = []
        self.wiring_dialogs = []
        self.prepared = []

        def wiring_dialog_factory(diagram_type, parent):
            self.dialog_types.append(diagram_type)
            self.dialogs.append(True)
            dialog = QDialog(parent)
            dialog.setModal(True)
            self.wiring_dialogs.append(dialog)
            return dialog

        self.page = AmplifierPage(
            config_path_provider=lambda: "config.json",
            run_provider=lambda: self.prepared.append(True) or self.run,
            driver_mode_provider=lambda: True,
            connection_dialog_factory=wiring_dialog_factory,
            plot_widget_factory=lambda parent: Plot(parent),
            log_callback=self.logs.append,
            error_callback=self.errors.append,
            archival_run_id_provider=lambda: self.run.run_id,
        )
        self.addCleanup(_destroy_widget, self.page)
        self.page.bind_controller(self.controller)

        self.assertEqual(self.page.amplifier_test_btn.text(), "开始测试")
        self.assertTrue(self.page.amplifier_test_btn.isEnabled())
        self.assertFalse(self.page.stop_btn.isEnabled())
        self.assertFalse(hasattr(self.page, "result_table"))

        self.assertEqual(self.controller.signals.message.slots, [])
        self.assertEqual(self.controller.signals.rejected.slots, [])

    def _select_cable_loss(
        self,
        filename: str = "20261111T010203Z_a1b2c3d4.json",
        created_at: str = "2026-11-11T01:02:03+00:00",
    ) -> None:
        self.page.show_loaded_cable_loss(
            path=f"test_results/cable_loss/{filename}",
            filename=filename,
            created_at=created_at,
            sha256="a" * 64,
            size_bytes=128,
        )

    def _select_driver_mapping(
        self,
        filename: str = "20261110T050607Z_0f1e2d3c.json",
        created_at: str = "2026-11-10T05:06:07+00:00",
    ) -> None:
        self.page.show_loaded_driver_mapping(
            path=f"test_results/driver_mapping/{filename}",
            filename=filename,
            created_at=created_at,
            sha256="b" * 64,
            size_bytes=256,
        )

    def _select_both_inputs(self) -> None:
        self._select_cable_loss()
        self._select_driver_mapping()

    def _accept_wiring(self) -> None:
        self.wiring_dialogs[-1].accept()

    def _reject_wiring(self) -> None:
        self.wiring_dialogs[-1].reject()

    def test_start_forwards_command_to_controller(self):
        self._select_both_inputs()
        self.page.start_measurement()
        self._accept_wiring()
        command = self.controller.calls[0][1]
        self.assertIsInstance(command, MeasurementCommand)
        self.assertEqual(command.config_path, "config.json")
        self.assertEqual(dict(command.options), {})
        self.assertIs(command.prepared_run, self.run)
        self.assertEqual(
            command.cable_loss_path,
            Path("test_results") / "cable_loss" / "20261111T010203Z_a1b2c3d4.json",
        )
        self.assertEqual(
            command.driver_mapping_path,
            Path("test_results")
            / "driver_mapping"
            / "20261110T050607Z_0f1e2d3c.json",
        )
        self.assertEqual(command.cable_loss_digest.sha256, "a" * 64)
        self.assertEqual(command.cable_loss_digest.size_bytes, 128)
        self.assertEqual(command.driver_mapping_digest.sha256, "b" * 64)
        self.assertEqual(command.driver_mapping_digest.size_bytes, 256)

    def test_start_ignores_a_stale_mapping_selection_when_driver_is_disabled(self):
        self._select_both_inputs()
        self.page._driver_mode_provider = lambda: False

        self.page.start_measurement()
        self._accept_wiring()

        command = self.controller.calls[0][1]
        self.assertEqual(
            command.cable_loss_path,
            Path("test_results") / "cable_loss" / "20261111T010203Z_a1b2c3d4.json",
        )
        self.assertIsNone(command.driver_mapping_path)
        self.assertIsNone(command.driver_mapping_digest)

    def test_missing_current_run_does_not_start_measurement(self):
        self._select_both_inputs()
        self.page._run_provider = lambda: None

        self.page.start_measurement()

        self.assertEqual(self.controller.calls, [])
        self.page._run_provider = lambda: type(
            "LegacyRun", (), {"run_id": "legacy", "run_repository": object()}
        )()
        self.page.start_measurement()
        self.assertEqual(self.controller.calls, [])

    def test_rebinding_the_controller_voids_an_open_confirmation(self):
        self._select_both_inputs()
        checked = self.controller
        replacement = Controller()

        self.page.start_measurement()
        # 确认期间 controller 被重新绑定即作废本次确认，启动不能落到事前检查过的
        # controller，也不能落到新的 controller。
        self.page.bind_controller(replacement)
        self._accept_wiring()

        self.assertEqual(checked.calls, [])
        self.assertEqual(replacement.calls, [])
        self.assertIsNone(self.page._wiring)
        self.assertFalse(self.page._page_session.snapshot().confirmation_pending)

    def test_the_wiring_dialog_return_goes_through_the_shared_session(self):
        self._select_both_inputs()
        self.page.start_measurement()
        wiring = self.page._wiring
        self.assertIsNotNone(wiring)
        self.assertIs(wiring.token, self.page._page_session.confirmation_token)
        adapter = self.page.quick_controls.adapter
        self.assertFalse(adapter.canStart)
        self.assertFalse(adapter.canStop)
        self.assertFalse(adapter.canLoad)
        self.assertEqual(adapter.statusText, "等待确认路径 1 接线")
        self.assertEqual(self.prepared, [True])
        self._reject_wiring()
        self.assertIsNone(self.page._wiring)
        self.assertEqual(self.controller.calls, [])

    def test_accepted_start_counts_match_the_shared_session_and_controller(self):
        self._select_both_inputs()
        self.page.start_measurement()
        self._accept_wiring()
        snapshot = self.page._page_session.snapshot()
        self.assertEqual((snapshot.start_confirmations, snapshot.start_commits), (1, 1))
        self.assertEqual([call[0] for call in self.controller.calls], ["start"])
        # preflight 与确认后的 revalidate 各读一次当前运行：令牌按“同一运行对象”判定。
        self.assertEqual(self.prepared, [True, True])

    def test_a_late_confirmation_for_a_replaced_run_does_not_start(self):
        self._select_both_inputs()
        self.page.start_measurement()
        wiring = self.page._wiring
        # 同一个 run_id 换成新实例也算换运行：确认期间冻结的对象才是本次启动的运行。
        self.run = type(self.run)()
        self.page._finish_wiring(wiring, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(self.page._page_session.snapshot().start_commits, 0)

    def test_a_late_confirmation_for_a_changed_selection_does_not_start(self):
        self._select_both_inputs()
        self.page.start_measurement()
        wiring = self.page._wiring
        self._select_cable_loss("other.json", "2026-11-12T04:05:06+00:00")
        self.page._finish_wiring(wiring, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [])
        self.assertFalse(self.page._page_session.snapshot().confirmation_pending)

    def test_an_active_run_invalidates_the_open_confirmation(self):
        self._select_both_inputs()
        self.page.start_measurement()
        state = type("State", (), {
            "kind": MeasurementKind.AMPLIFIER,
            "status": MeasurementStatus.RUNNING,
            "is_active": True,
        })()
        self.controller.state = state
        self.controller.signals.state_changed.emit(state)
        self.assertIsNone(self.page._wiring)
        self.assertFalse(self.page._page_session.snapshot().confirmation_pending)
        self.assertFalse(self.page.quick_controls.adapter.canStart)
        self.assertEqual(self.controller.calls, [])

    def test_closing_the_page_cancels_the_open_confirmation(self):
        self._select_both_inputs()
        self.page.start_measurement()
        self.page.close()
        self.assertIsNone(self.page._wiring)
        self.assertTrue(self.page._page_session.closed)
        self.assertFalse(self.page._page_session.snapshot().confirmation_pending)

    def test_an_active_run_on_another_stage_shows_idle_text_and_blocks_start(self):
        state = type("State", (), {
            "kind": MeasurementKind.CABLE_LOSS,
            "status": MeasurementStatus.RUNNING,
            "is_active": True,
        })()
        self.controller.state = state
        self.controller.signals.state_changed.emit(state)
        adapter = self.page.quick_controls.adapter
        self.assertFalse(adapter.canStart)
        self.assertFalse(adapter.canStop)
        self.assertFalse(adapter.canLoad)
        self.assertEqual(adapter.statusText, "等待测量")

    def test_a_terminal_run_returns_the_control_text_to_idle(self):
        state = type("State", (), {
            "kind": MeasurementKind.AMPLIFIER,
            "status": MeasurementStatus.COMPLETED,
            "is_active": False,
        })()
        self.controller.state = state
        self.controller.signals.state_changed.emit(state)
        adapter = self.page.quick_controls.adapter
        self.assertTrue(adapter.canStart)
        self.assertFalse(adapter.canStop)
        self.assertTrue(adapter.canLoad)
        self.assertEqual(adapter.statusText, "等待测量")

    def test_rejected_launch_keeps_the_previous_result_and_reports_the_error(self):
        self._select_both_inputs()
        self.page.update_realtime({
            "frequency": "2.4",
            "sweep_data": {"input_power_dut": [-10.0], "output_power_dut": [2.0]},
        })

        def launch(_command):
            self.controller.signals.data_update.emit({
                "frequency": "3.5",
                "sweep_data": {"input_power_dut": [-9.0], "output_power_dut": [3.0]},
            })
            self.controller.signals.error.emit("启动被拒绝")
            return False

        self.controller.start_amplifier = launch
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(self.page.realtime_buffer.frequencies, [2.4])
        self.assertEqual(self.errors, ["启动被拒绝"])
        self.assertEqual(self.page._page_session.snapshot().start_commits, 0)

    def test_a_synchronous_result_is_replayed_once_for_an_accepted_start(self):
        self._select_both_inputs()
        self.page.update_realtime({
            "frequency": "2.4",
            "sweep_data": {"input_power_dut": [-10.0], "output_power_dut": [2.0]},
        })

        def launch(_command):
            self.controller.signals.data_update.emit({
                "frequency": "3.5",
                "sweep_data": {"input_power_dut": [-9.0], "output_power_dut": [3.0]},
            })
            self.controller.signals.finished.emit()
            return True

        self.controller.start_amplifier = launch
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(self.page.realtime_buffer.frequencies, [3.5])
        self.assertEqual(self.page._page_session.snapshot().start_commits, 1)

    def test_a_recovery_event_arriving_during_launch_is_replayed_once(self):
        self._select_both_inputs()
        received = []

        def receive(_self, event, state):
            received.append((type(event).__name__, self.page._archival_pending))

        self.page._recovery = type(
            "Recovery",
            (),
            {
                "clear": lambda self: None,
                "sync_state": lambda self, state: None,
                "close": lambda self: None,
                "receive": receive,
            },
        )()
        event = type(
            "Progress",
            (),
            {
                "run_id": "run-amplifier",
                "phase": "reconnecting",
                "device_kind": "power_supply",
                "supply_id": "PS1",
                "message": "reconnecting",
                "done": 0,
                "total": 0,
                "attempt": 0,
            },
        )()

        def launch(_command):
            self.controller.signals.recovery_progress.emit(event)
            return True

        self.controller.start_amplifier = launch
        self.page.start_measurement()
        self._accept_wiring()
        # 只有启动被接受、归档等待已发布之后才交付恢复事件；直接处理会让
        # (_archival_pending) 为 False，从而区分“未暂存”的错误实现。
        self.assertEqual(received, [("Progress", True)])

    def test_driver_off_start_freezes_only_the_cable_loss_snapshot(self):
        self._select_both_inputs()
        self.page._driver_mode_provider = lambda: False
        self.page.start_measurement()
        wiring = self.page._wiring
        # 无驱放：启动请求省略映射输入，但仍冻结选择那一刻的线损路径与摘要。
        expected = self.page._calibration.launch_inputs(requires_driver_mapping=False)
        request = wiring.token.request
        self.assertEqual(request.cable_loss_path, Path(expected.cable_loss_path))
        self.assertEqual(request.cable_loss_digest, expected.cable_loss_digest)
        self.assertIsNone(request.driver_mapping_path)
        self.assertIsNone(request.driver_mapping_digest)
        self._accept_wiring()

    def test_driver_on_start_snapshot_matches_the_e2_selection_snapshot(self):
        self._select_both_inputs()
        expected = self.page._calibration.launch_inputs(requires_driver_mapping=True)
        before = list(self.controller.calls)
        self.page.start_measurement()
        wiring = self.page._wiring
        request = wiring.token.request
        self.assertEqual(
            (
                request.cable_loss_path,
                request.driver_mapping_path,
                request.cable_loss_digest,
                request.driver_mapping_digest,
            ),
            (
                Path(expected.cable_loss_path),
                Path(expected.driver_mapping_path),
                expected.cable_loss_digest,
                expected.driver_mapping_digest,
            ),
        )
        self._accept_wiring()
        command = self.controller.calls[0][1]
        self.assertEqual(
            (
                command.cable_loss_path,
                command.driver_mapping_path,
                command.cable_loss_digest,
                command.driver_mapping_digest,
            ),
            (
                Path(expected.cable_loss_path),
                Path(expected.driver_mapping_path),
                expected.cable_loss_digest,
                expected.driver_mapping_digest,
            ),
        )
        # 提交后再改选输入不会改写已经冻结的本次启动命令。
        frozen = self.controller.calls[0][1]
        self._select_cable_loss("other.json", "2026-11-12T04:05:06+00:00")
        self.assertEqual(self.controller.calls, before + [("start", frozen)])
        self.assertIs(self.controller.calls[0][1], frozen)
        self.assertEqual(frozen.cable_loss_digest, expected.cable_loss_digest)

    def test_load_button_offers_both_inputs_and_emits_the_chosen_request(self):
        cable_requests = []
        driver_requests = []
        self.page.load_cable_loss_requested.connect(
            lambda: cable_requests.append(True)
        )
        self.page.load_driver_mapping_requested.connect(
            lambda: driver_requests.append(True)
        )

        with patch(
            "presentation.qt.amplifier_page.choose_load_target",
            return_value="cable_loss",
        ):
            self.page.load_data_btn.click()
        with patch(
            "presentation.qt.amplifier_page.choose_load_target",
            return_value="driver_mapping",
        ):
            self.page.load_data_btn.click()
        with patch(
            "presentation.qt.amplifier_page.choose_load_target",
            return_value=None,
        ):
            self.page.load_data_btn.click()

        self.assertEqual(cable_requests, [True])
        self.assertEqual(driver_requests, [True])

    def test_load_dialog_lists_both_inputs_with_their_current_sources(self):
        self._select_cable_loss()
        captured = []

        def choose(_parent, targets):
            captured.extend(targets)
            return None

        with patch(
            "presentation.qt.amplifier_page.choose_load_target", side_effect=choose
        ):
            self.page.load_data_btn.click()

        self.assertEqual(
            [target.key for target in captured], ["cable_loss", "driver_mapping"]
        )
        self.assertIn("20261111T010203Z_a1b2c3d4.json", captured[0].source)
        self.assertIn("2026-11-11T01:02:03+00:00", captured[0].source)
        self.assertIsNone(captured[1].source)

    def test_selected_inputs_are_visible_in_the_load_tooltip(self):
        # 两类输入互不关联：来源文件与测量时间可以来自不同日期和运行。
        self._select_cable_loss("20261111T010203Z_a1b2c3d4.json", "2026-11-11T01:02:03+00:00")
        self._select_driver_mapping("20261110T050607Z_0f1e2d3c.json", "2026-11-10T05:06:07+00:00")

        cable = self.page.cable_loss_selection
        driver = self.page.driver_mapping_selection
        self.assertIsNotNone(cable)
        self.assertIsNotNone(driver)
        self.assertEqual(cable.filename, "20261111T010203Z_a1b2c3d4.json")
        self.assertEqual(driver.filename, "20261110T050607Z_0f1e2d3c.json")
        self.assertNotEqual(cable.created_at, driver.created_at)
        tooltip = self.page.load_data_btn.toolTip()
        for expected in (
            cable.filename,
            cable.created_at,
            driver.filename,
            driver.created_at,
        ):
            self.assertIn(expected, tooltip)
        self.assertIn("已选择主功放线损测量结果", self.logs[-2])
        self.assertIn("已选择主功放驱动映射测量结果", self.logs[-1])

    def test_without_selections_the_tooltip_prompts_per_driver_mode(self):
        self.assertIsNone(self.page.cable_loss_selection)
        self.assertIsNone(self.page.driver_mapping_selection)
        tooltip = self.page.load_data_btn.toolTip()
        self.assertIn("线损数据：未选择", tooltip)
        self.assertIn("驱放数据：未选择", tooltip)
        # 驱动关闭时加载目标里不再有驱放一项，tooltip 也不再列它。
        self.page._driver_mode_provider = lambda: False
        self.page.on_activated()
        self.assertNotIn("驱放数据", self.page.load_data_btn.toolTip())
        self.assertEqual(
            [target.key for target in self.page._load_targets()], ["cable_loss"]
        )
        self.page._driver_mode_provider = lambda: True
        self.page.on_activated()
        self.assertIn("驱放数据", self.page.load_data_btn.toolTip())

    def test_start_without_required_inputs_neither_connects_nor_starts(self):
        self.page.start_measurement()

        self.assertEqual(self.prepared, [])
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(
            self.errors,
            ["请先加载主功放使用的线损测量结果和驱动映射测量结果"],
        )
        self.assertIn("未选择主功放必需的校准输入，主功放测试未启动", self.logs)
        self.assertNotIn("测量结束后将自动归档结果", self.logs)

    def test_data_shows_gain_efficiency_and_dc_power(self):
        self._select_both_inputs()
        self.page.start_measurement()
        self._accept_wiring()

        self.controller.signals.data_update.emit(
            {
                "frequency": 1.0,
                "sweep_data": {
                    "input_power_dut": [-20.0],
                    "output_power_dut": [15.0],
                    "gain": [35.0],
                    "efficiency": [0.29],
                    "dc_power": [11.0],
                },
            }
        )

        self.assertEqual(len(self.page.amplifier_plot_widget.updated), 1)
        self.assertEqual(self.page.readout.frequency_text(), "1.0")
        metrics = {metric.label: metric.value for metric in self.page.readout.metrics()}
        self.assertEqual(metrics["输出功率"], "15.0")
        self.assertEqual(metrics["增益"], "35.0")
        self.assertEqual(metrics["效率"], "0.3")
        self.assertEqual(metrics["DC功耗"], "11.00")
        self.assertIn("效率", metrics)

    def test_driver_on_requires_both_inputs(self):
        # 有驱放：只选线损仍不够，驱动映射也必须显式选择。
        self._select_cable_loss()
        self.page.start_measurement()
        self.assertEqual(self.errors, ["请先加载主功放使用的驱动映射测量结果"])
        self.assertEqual(self.controller.calls, [])

    def test_driver_off_requires_only_cable_loss(self):
        # 无驱放：同一份线损就满足要求，不需要、也不要求驱动映射选择。
        self._select_cable_loss()
        self.page._driver_mode_provider = lambda: False
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.controller.calls[0][0], "start")

    def test_a_busy_measurement_is_reported_before_missing_inputs(self):
        self.controller.state = type(
            "State",
            (),
            {
                "kind": MeasurementKind.CABLE_LOSS,
                "status": MeasurementStatus.RUNNING,
                "is_active": True,
            },
        )()
        self.page.start_measurement()

        self.assertEqual(self.prepared, [])
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(self.errors, [])
        self.assertIn("已有测量正在运行", self.logs)
        self.assertNotIn("未选择主功放必需的校准输入，主功放测试未启动", self.logs)

    def test_driver_mode_change_is_revalidated_before_each_start(self):
        # 先用无驱放规则：只有线损即可。
        self._select_cable_loss()
        self.page._driver_mode_provider = lambda: False
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(len(self.controller.calls), 1)

        # 配置改成有驱放后，同一个页面在下一次开始时重新要求驱动映射。
        self.controller.calls.clear()
        self.page._driver_mode_provider = lambda: True
        self.page.start_measurement()
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(
            self.errors[-1], "请先加载主功放使用的驱动映射测量结果"
        )

    def test_driver_off_ignores_a_stale_driver_mapping_selection(self):
        # 先在有驱放下选好两类输入，再切到无驱放：旧的驱动映射选择保留但不参与检查。
        self._select_both_inputs()
        self.page._driver_mode_provider = lambda: False
        self.page.on_activated()
        self.page.start_measurement()
        self._accept_wiring()

        self.assertEqual(self.errors, [])
        self.assertEqual(self.controller.calls[0][0], "start")
        self.assertEqual(
            [target.key for target in self.page._load_targets()], ["cable_loss"]
        )
        self.assertIsNotNone(self.page.driver_mapping_selection)

    def test_switching_back_to_driver_on_rechecks_the_saved_selection(self):
        self._select_both_inputs()
        self.page._driver_mode_provider = lambda: False
        self.page.on_activated()
        self.page._driver_mode_provider = lambda: True
        self.page.on_activated()

        # 切回有驱放不需要重新选择：已有选择重新成为必需输入并照常通过。
        self.assertEqual(
            [target.key for target in self.page._load_targets()],
            ["cable_loss", "driver_mapping"],
        )
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.controller.calls[0][0], "start")

    def test_selection_survives_page_switch_and_can_be_replaced(self):
        self._select_both_inputs()
        self.page.on_deactivated()
        self.page.on_activated()
        self.assertEqual(
            self.page.cable_loss_selection.filename, "20261111T010203Z_a1b2c3d4.json"
        )
        self.assertEqual(
            self.page.driver_mapping_selection.filename,
            "20261110T050607Z_0f1e2d3c.json",
        )

        self._select_cable_loss("second.json", "2026-11-12T04:05:06+00:00")
        self.assertEqual(self.page.cable_loss_selection.filename, "second.json")
        self.assertIn("second.json", self.page.load_data_btn.toolTip())
        # 替换线损不会影响驱动映射选择。
        self.assertEqual(
            self.page.driver_mapping_selection.filename,
            "20261110T050607Z_0f1e2d3c.json",
        )

    def test_result_signal_is_not_subscribed(self):
        """测量结果只在应用层保存与归档，页面不再接收结果信号做展示。"""
        self.assertEqual(self.controller.signals.result.slots, [])

    def test_realtime_data_updates_the_browse_plot(self):
        self.controller.signals.data_update.emit(
            {"frequency": "4.0", "sweep_data": {"output_power_dut": [10]}}
        )

        self.assertEqual(self.page.amplifier_plot_widget.updated[-1]["frequency"], "4.0")
        self.assertEqual(self.page.realtime_buffer.frequencies, [4.0])

    def test_data_from_another_measurement_stage_does_not_create_frequency_chips(self):
        self.controller.state = type(
            "State", (), {"kind": MeasurementKind.CABLE_LOSS, "is_active": True}
        )()

        self.controller.signals.data_update.emit(
            {"frequency": "4.0", "sweep_data": {"output_power_dut": [10]}}
        )

        self.assertEqual(self.page.realtime_buffer.frequencies, [])
        self.assertEqual(self.page.amplifier_plot_widget.frequency_rows, [])

    def test_filmstrip_tracks_measured_frequencies_and_selects_on_click(self):
        for frequency, output in (("1.0", 2.0), ("2.0", 3.0)):
            self.controller.signals.data_update.emit(
                {
                    "frequency": frequency,
                    "sweep_data": {"output_power_dut": [output]},
                }
            )
        plot = self.page.amplifier_plot_widget

        self.assertEqual(plot.frequency_rows[-1], ((1.0, 2.0), 1))

        plot.frequency_selected.emit(1.0)

        self.assertEqual(self.page.realtime_buffer.current_index, 0)
        self.assertEqual(plot.updated[-1]["frequency"], 1.0)
        self.assertEqual(self.page.readout.frequency_text(), "1.0")

    def test_readout_shows_the_latest_power_gain_efficiency_and_dc(self):
        self.controller.signals.data_update.emit(
            {
                "frequency": "4.0",
                "sweep_data": {
                    "output_power_dut": [10.5],
                    "gain": [20.1],
                    "efficiency": [45.2],
                    "dc_power": [12.34],
                },
            }
        )

        readout = self.page.readout

        self.assertEqual(readout.frequency_text(), "4.0")
        self.assertEqual(readout.unit_text(), "GHz")
        self.assertEqual(
            [metric.value for metric in readout.metrics()],
            ["10.5", "20.1", "45.2", "12.34"],
        )
        self.assertEqual(
            [metric.unit for metric in readout.metrics()],
            ["dBm", "dB", "%", "W"],
        )

    def test_the_page_result_state_owns_compression_target_bands_per_frequency(self):
        self.assertIsInstance(self.page.realtime_buffer, AmplifierResults)
        self.controller.signals.data_update.emit(
            {
                "frequency": "2.4",
                "small_signal_gain_db": 30.0,
                "compression_type": "3dB",
                "sweep_data": {"output_power_dut": [10]},
            }
        )
        self.controller.signals.data_update.emit(
            {
                "frequency": "3.5",
                "small_signal_gain_db": 35.0,
                "compression_type": "1dB",
                "sweep_data": {"output_power_dut": [11]},
            }
        )

        self.assertEqual(
            self.page.realtime_buffer.bands_for(2.4),
            compression_target_bands(30.0, "3dB"),
        )
        self.assertEqual(
            self.page.realtime_buffer.bands_for(3.5),
            compression_target_bands(35.0, "1dB"),
        )
        # 浏览到旧频点时目标带跟着频点走，不沿用最新频点的那一条。
        self.page.select_frequency(2.4)
        self.assertEqual(
            self.page.realtime_buffer.bands_for(
                self.page.realtime_buffer.current()["frequency"]
            ),
            compression_target_bands(30.0, "3dB"),
        )

    def test_points_without_compression_facts_do_not_fabricate_target_bands(self):
        self.controller.signals.data_update.emit(
            {"frequency": "2.4", "sweep_data": {"output_power_dut": [10]}}
        )
        self.assertEqual(self.page.realtime_buffer.bands_for(2.4), ())

        self.controller.signals.data_update.emit(
            {
                "frequency": "2.4",
                "small_signal_gain_db": 28.0,
                "compression_type": "3dB",
                "sweep_data": {"output_power_dut": [10]},
            }
        )
        self.assertEqual(
            self.page.realtime_buffer.bands_for(2.4),
            compression_target_bands(28.0, "3dB"),
        )

    def test_clearing_the_display_also_drops_the_target_bands(self):
        self.controller.signals.data_update.emit(
            {
                "frequency": "2.4",
                "small_signal_gain_db": 30.0,
                "compression_type": "3dB",
                "sweep_data": {"output_power_dut": [10]},
            }
        )
        self.assertTrue(self.page.realtime_buffer.bands_for(2.4))

        self.page.reset_realtime_data()

        self.assertEqual(self.page.realtime_buffer.frequencies, [])
        self.assertEqual(self.page.realtime_buffer.bands_for(2.4), ())

    def test_terminal_events_finalize_the_shared_result_state_without_a_redraw(self):
        page = self.page
        for name, emit in (
            ("stopped", lambda: self.controller.signals.stopped.emit("用户停止")),
            ("error", lambda: self.controller.signals.error.emit("失败")),
            ("finished", lambda: self.controller.signals.finished.emit()),
        ):
            with self.subTest(event=name):
                page.clear_realtime_data()
                self.controller.state = type(
                    "State",
                    (),
                    {
                        "kind": MeasurementKind.AMPLIFIER,
                        "status": MeasurementStatus.RUNNING,
                        "is_active": True,
                    },
                )()
                self.controller.signals.data_update.emit(
                    {
                        "frequency": "2.4",
                        "small_signal_gain_db": 30.0,
                        "compression_type": "3dB",
                        "sweep_data": {"output_power_dut": [10]},
                    }
                )
                self.assertTrue(page.realtime_buffer.pending)
                updates = len(page.amplifier_plot_widget.updated)

                emit()

                # 终止事件的刷新只交出已经画出的最后一帧：共享状态不再挂起，
                # 但不会为终止事件额外重画一次 Widgets 图表。
                self.assertFalse(page.realtime_buffer.pending)
                self.assertEqual(page.realtime_buffer.frequencies, [2.4])
                self.assertEqual(len(page.amplifier_plot_widget.updated), updates)

    def test_the_quick_session_reuses_the_same_amplifier_result_state(self):
        from presentation.qt.quick.measurement_session import AmplifierSession

        self.assertIs(AmplifierSession.buffer_type, AmplifierResults)

    def test_stop_and_error_restore_controls(self):
        self.controller.signals.state_changed.emit(type("State", (), {
            "kind": MeasurementKind.AMPLIFIER, "is_active": True,
        })())
        self.assertFalse(self.page.amplifier_test_btn.isEnabled())
        self.page.stop_measurement()
        self.assertEqual(self.controller.calls, [("stop",)])
        self.controller.state = type("State", (), {
            "kind": MeasurementKind.AMPLIFIER, "is_active": False,
            "status": MeasurementStatus.FAILED,
        })()
        self.controller.worker = object()
        self.controller.signals.state_changed.emit(self.controller.state)
        self.controller.signals.error.emit("失败")
        # 终态事件到达时 worker 还没收完线程：开始/加载保持关闭，直到 thread_finished。
        self.assertFalse(self.page.amplifier_test_btn.isEnabled())
        self.controller.worker = None
        self.controller.signals.thread_finished.emit()
        self.assertTrue(self.page.amplifier_test_btn.isEnabled())

    def test_control_buttons_follow_the_shared_state_binding(self):
        self.assertEqual(
            self.page.controls.supported_actions,
            frozenset(
                {
                    MeasurementAction.START,
                    MeasurementAction.STOP,
                }
            ),
        )
        self.controller.signals.state_changed.emit(type("State", (), {
            "kind": MeasurementKind.AMPLIFIER, "is_active": True,
        })())
        self.assertFalse(self.page.amplifier_test_btn.isEnabled())
        self.assertTrue(self.page.stop_btn.isEnabled())

        self.controller.state = type("State", (), {
            "kind": MeasurementKind.AMPLIFIER, "is_active": False,
            "status": MeasurementStatus.COMPLETED,
        })()
        self.controller.worker = object()
        self.controller.signals.state_changed.emit(self.controller.state)
        self.controller.signals.finished.emit()
        # 收尾窗口内开始仍关闭；thread_finished 后恢复。
        self.assertFalse(self.page.amplifier_test_btn.isEnabled())
        self.assertFalse(self.page.stop_btn.isEnabled())
        self.controller.worker = None
        self.controller.signals.thread_finished.emit()
        self.assertTrue(self.page.amplifier_test_btn.isEnabled())
        self.assertFalse(self.page.stop_btn.isEnabled())

    def test_stop_shares_the_row_with_start_and_load_sits_below(self):
        page = self.page
        page.resize(1200, 800)
        page.show()
        self.app.processEvents()
        start_top = page.amplifier_test_btn.geometry().top()
        self.assertEqual(page.stop_btn.geometry().top(), start_top)
        self.assertLess(
            page.amplifier_test_btn.geometry().left(),
            page.stop_btn.geometry().left(),
        )
        self.assertLess(start_top, page.load_data_btn.geometry().top())
        self.assertEqual(
            page.load_data_btn.geometry().top(),
            page.show_amp_diagram_btn.geometry().top(),
        )
        page.close()

    def test_left_column_holds_controls_and_result_surface_takes_the_right(self):
        from PySide6.QtWidgets import QFrame

        page = self.page
        page.resize(1600, 900)
        page.show()
        self.app.processEvents()
        result = page.findChild(QFrame, "measurementResultSurface")
        self.assertIsNotNone(result)
        # 左栏宽度取 theme 里的固定值，与另三个左栏页面保持一致。
        self.assertEqual(page.control_panel.width(), MEASUREMENT_LEFT_PANEL_WIDTH)
        self.assertLess(
            page.control_panel.x() + page.control_panel.width(),
            result.x(),
        )
        self.assertIs(page.amplifier_plot_widget.parentWidget(), result)
        page.close()

    def test_status_slot_sits_below_the_measurement_controls(self):
        """左栏在控制面下面留出状态区：进度与日志由窗口挂进来。"""
        from PySide6.QtWidgets import QFrame

        page = self.page
        page.resize(1200, 900)
        page.show()
        self.app.processEvents()
        control = page.findChild(QFrame, "measurementSurface")
        self.assertIs(page.status_slot.parentWidget(), control.parentWidget())
        self.assertGreaterEqual(page.status_slot.y(), control.y() + control.height())
        page.close()

    def test_page_is_split_into_control_and_result_surfaces(self):
        from PySide6.QtWidgets import QFrame

        control = self.page.findChild(QFrame, "measurementSurface")
        result = self.page.findChild(QFrame, "measurementResultSurface")
        self.assertIsNotNone(control)
        self.assertIsNotNone(result)
        self.assertIsNot(control, result)
        self.assertIs(control.parentWidget(), self.page.control_panel)
        self.assertIs(result.parentWidget(), self.page)

    def test_page_has_no_group_boxes(self):
        from PySide6.QtWidgets import QGroupBox

        self.assertEqual(self.page.findChildren(QGroupBox), [])

    def test_start_is_the_only_primary_action(self):
        self.assertTrue(self.page.amplifier_test_btn.property("highlighted"))
        self.assertFalse(self.page.stop_btn.property("highlighted"))
        self.assertFalse(self.page.load_data_btn.property("highlighted"))
        self.assertFalse(self.page.show_amp_diagram_btn.property("highlighted"))

    def test_start_and_stop_share_a_row_and_load_sits_left_of_the_diagram(self):
        root = self.page.quick_controls.rootObject()
        names = (
            "startCableLoss", "stopCableLoss",
            "loadCableLoss", "viewCableDiagram",
        )
        self.assertTrue(all(root.findChild(QObject, name) is not None for name in names))
        self.assertGreater(root.property("implicitHeight"), 0)

    def test_control_surface_has_no_calibration_section(self):
        from PySide6.QtWidgets import QFrame

        control = self.page.findChild(QFrame, "measurementSurface")
        captions = [
            label.text()
            for label in control.findChildren(QLabel)
            if label.property("role") == "sectionCaption"
        ]
        self.assertEqual(captions, ["测量控制"])
        self.assertFalse(hasattr(self.page, "cable_loss_source_label"))
        self.assertFalse(hasattr(self.page, "driver_mapping_source_label"))
        self.assertFalse(hasattr(self.page, "cable_loss_input_row"))
        self.assertFalse(hasattr(self.page, "driver_mapping_input_row"))

    def test_driver_off_keeps_one_load_entry_and_drops_the_driver_target(self):
        self.page._driver_mode_provider = lambda: False
        self.page.on_activated()

        self.assertFalse(self.page.load_data_btn.isHidden())
        self.assertEqual(
            [target.key for target in self.page._load_targets()], ["cable_loss"]
        )

        # 只剩一种数据时与单来源页一样直接进入文件选择，不弹选择框。
        requests = []
        self.page.load_cable_loss_requested.connect(lambda: requests.append(True))
        with patch(
            "presentation.qt.amplifier_page.choose_load_target"
        ) as chooser:
            self.page.load_data_btn.click()
        chooser.assert_not_called()
        self.assertEqual(requests, [True])

        self.page._driver_mode_provider = lambda: True
        self.page.on_activated()
        self.assertEqual(
            [target.key for target in self.page._load_targets()],
            ["cable_loss", "driver_mapping"],
        )

    def test_result_surface_wraps_the_plot_and_only_adds_a_title(self):
        from PySide6.QtWidgets import QFrame

        result = self.page.findChild(QFrame, "measurementResultSurface")
        self.assertIs(self.page.amplifier_plot_widget.parentWidget(), result)
        captions = [
            label.text()
            for label in result.findChildren(QLabel)
            if label.property("role") == "sectionCaption"
        ]
        self.assertEqual(captions, ["测量结果"])
        self.assertFalse(hasattr(self.page, "amplifier_metric_label"))

    def test_stage_summary_starts_at_not_started(self):
        summary = self.page.stage_summary()

        self.assertFalse(summary.has_data)
        self.assertEqual(summary.headline, NOT_STARTED)

    def test_stage_summary_follows_the_displayed_frequencies(self):
        self.page.update_realtime({
            "frequency": "2.4",
            "sweep_data": {
                "input_power_sg": [1.0, 2.0, 3.0],
                "output_power_driver": [4.0, 5.0, 6.0],
            },
        })

        summary = self.page.stage_summary()

        self.assertEqual(summary.headline, "1 频点")

    def test_clearing_realtime_data_returns_to_not_started(self):
        self.page.update_realtime({"frequency": "2.4"})

        self.page.reset_realtime_data()

        self.assertEqual(self.page.stage_summary().headline, NOT_STARTED)

    def test_repeated_identical_data_does_not_announce_twice(self):
        events = []
        self.page.stage_summary_changed.connect(lambda: events.append(True))
        payload = {
            "frequency": "2.4",
            "sweep_data": {
                "input_power_sg": [1.0],
                "output_power_driver": [2.0],
            },
        }

        self.page.update_realtime(payload)
        self.page.update_realtime(payload)

        self.assertEqual(len(events), 1, "摘要没变化就不重复刷新阶段条/页头")

    def test_close_disconnects_controller_signals(self):
        self.assertEqual(len(self.controller.signals.data_update.slots), 1)
        self.page.close()
        self.assertEqual(self.controller.signals.data_update.slots, [])
        self.page.close()

    def test_connection_diagram_follows_the_driver_mode(self):
        opened = []
        self.page._connection_dialog_factory = lambda diagram_type, _parent: (
            opened.append(diagram_type) or Dialog()
        )

        self.page._driver_mode_provider = lambda: True
        self.page.show_connection_diagram()
        self.page._driver_mode_provider = lambda: False
        self.page.show_connection_diagram()

        self.assertEqual(opened, ["amplifier_test", "amplifier_test_no_driver"])

    def test_run_console_shows_all_prerequisites(self):
        console = self.page.console

        self.assertEqual(console.run_time_text(), "已连接运行")
        self.assertEqual(console.run_id_tooltip(), "run-amplifier")
        self.assertIs(console.check_state("执行会话"), CheckState.READY)
        self.assertIs(console.check_state("线损结果"), CheckState.WAITING)
        self.assertIs(console.check_state("驱动映射结果"), CheckState.WAITING)
        self.assertIs(console.check_state("接线确认"), CheckState.OPTIONAL)
        self.assertIs(console.check_state("结果归档"), CheckState.WAITING)

    def test_console_input_checks_turn_ready_after_each_selection(self):
        self._select_cable_loss()
        self.assertIs(
            self.page.console.check_state("线损结果"), CheckState.READY
        )

        self._select_driver_mapping()
        self.assertIs(
            self.page.console.check_state("驱动映射结果"), CheckState.READY
        )

    def test_no_driver_mode_hides_and_skips_the_driver_mapping_check(self):
        self.page._driver_mode_provider = lambda: False

        self.page.on_activated()

        console = self.page.console
        self.assertIs(console.check_state("驱动映射结果"), CheckState.OPTIONAL)
        self.assertIn("无驱放", [
            check.detail for check in console.checks()
            if check.label == "驱动映射结果"
        ][0])
        self.assertEqual(
            [target.key for target in self.page._load_targets()], ["cable_loss"]
        )

        self._select_cable_loss()
        self._select_driver_mapping()
        self.assertIs(
            console.check_state("驱动映射结果"),
            CheckState.OPTIONAL,
            "无驱放模式即使有历史结果也不应变成必需项",
        )


if __name__ == "__main__":
    unittest.main()
