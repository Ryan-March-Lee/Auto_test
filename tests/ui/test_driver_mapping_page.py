import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QWidget

from application.dto import DriverMappingRawPoint, DriverPowerMappingMeasurementResult
from presentation.qt.driver_mapping_page import DriverMappingPage
from presentation.qt.measurement_console_model import CheckState
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_controls import MeasurementAction
from presentation.qt.measurement_state import (
    DriverMappingPageResultState,
    MeasurementKind,
    MeasurementStatus,
)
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
            "thread_finished",
        ):
            setattr(self, name, Signal())


class Controller:
    def __init__(self):
        self.signals = Signals()
        self.calls = []
        self.worker = None
        self.state = type(
            "State", (), {"kind": None, "status": MeasurementStatus.IDLE, "is_active": False}
        )()

    @property
    def is_busy(self):
        return self.state.is_active or self.worker is not None

    def start_driver_mapping(self, command):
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


class ImmediateDialog(QDialog):
    """``exec()`` 立即返回的离屏替身：查看动作用例不能卡在模态循环里。"""

    def exec(self):
        return QDialog.Rejected


class Plot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.updated = []
        self.panels = []
        self.frequency_selected = Signal()
        self.frequency_rows = []

    def update_plot(self, data):
        self.updated.append(data)

    def set_panels(self, panels):
        self.panels.append(tuple(panels))

    def set_frequencies(self, frequencies, current_index):
        self.frequency_rows.append((tuple(frequencies), current_index))

    def set_measured_frequencies(self, frequencies, current_index):
        self.frequency_rows.append((tuple(frequencies), current_index))


class DriverMappingPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.controller = Controller()
        self.dialog_types = []
        self.wiring_dialogs = []
        self.prepared = []
        self.dialogs = []
        self.logs = []
        self.errors = []
        self.realtime = []
        self.clears = []
        self.run = type("PreparedRun", (), {
            "run_id": "run-driver", "run_repository": object(),
            "run_directory": "runs/run-driver",
            "hardware_connection_path": lambda self: None,
        })()

        def wiring_dialog_factory(diagram_type, parent):
            self.dialog_types.append(diagram_type)
            self.dialogs.append(True)
            dialog = ImmediateDialog(parent)
            dialog.setModal(True)
            self.wiring_dialogs.append(dialog)
            return dialog

        self.page = DriverMappingPage(
            config_path_provider=lambda: "config.json",
            run_provider=lambda: self.prepared.append(True) or self.run,
            connection_dialog_factory=wiring_dialog_factory,
            plot_widget_factory=lambda parent: Plot(parent),
            realtime_data_callback=self.realtime.append,
            clear_realtime_callback=lambda: self.clears.append(True),
            log_callback=self.logs.append,
            error_callback=self.errors.append,
            archival_run_id_provider=lambda: self.run.run_id,
        )
        self.page.bind_controller(self.controller)
        self.addCleanup(_destroy_widget, self.page)

        self.assertEqual(self.page.driver_mapping_btn.text(), "开始测试")
        self.assertTrue(self.page.driver_mapping_btn.isEnabled())
        self.assertFalse(self.page.driver_stop_btn.isEnabled())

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

    def _accept_wiring(self):
        self.wiring_dialogs[-1].accept()

    def _reject_wiring(self):
        self.wiring_dialogs[-1].reject()

    def test_start_forwards_explicit_command_after_preparation(self):
        self._select_cable_loss()
        self.page.start_measurement()
        self._accept_wiring()
        # preflight 与确认后的 revalidate 各读一次当前运行：确认令牌按“同一运行对象”
        # 判定，重做检查才能发现确认期间换运行/换 controller。
        self.assertEqual(self.prepared, [True, True])
        self.assertEqual(self.controller.calls[0][0], "start")
        self.assertIsInstance(self.controller.calls[0][1], MeasurementCommand)
        command = self.controller.calls[0][1]
        self.assertEqual(command.config_path, "config.json")
        self.assertIs(command.prepared_run, self.run)
        self.assertEqual(
            command.cable_loss_path,
            Path("test_results") / "cable_loss" / "20261111T010203Z_a1b2c3d4.json",
        )
        self.assertEqual(command.cable_loss_digest.sha256, "a" * 64)
        self.assertEqual(command.cable_loss_digest.size_bytes, 128)
        self.assertIsNone(command.driver_mapping_path)
        self.assertEqual(self.clears, [True])

    def test_start_without_selected_cable_loss_does_not_connect_or_start(self):
        self.page.start_measurement()
        self.assertEqual(self.prepared, [])
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(self.errors, ["请先加载驱动映射使用的线损测量结果"])
        self.assertIn("未选择线损测量结果，驱动映射未启动", self.logs)
        self.assertNotIn("测量结束后将自动归档结果", self.logs)

    def test_data_updates_the_realtime_plot_and_readout(self):
        self._select_cable_loss()
        self.page.start_measurement()

        self.controller.signals.data_update.emit(
            {
                "frequency": 1.0,
                "sweep_data": {
                    "input_power_sg": [-70.0, -69.0],
                    "output_power_driver": [-29.9, -28.9],
                },
            }
        )

        self.assertEqual(len(self.page.driver_plot_widget.updated), 1)
        self.assertEqual(self.page.readout.frequency_text(), "1.0")
        self.assertEqual(self.page.readout.unit_text(), "GHz")

    def test_a_busy_measurement_is_reported_before_the_missing_cable_loss(self):
        # 另一页测量运行时“开始”按钮仍可能被点到：先报告更直接的原因，
        # 不要误报线损缺失，也不要读取当前运行。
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
        self.assertNotIn("未选择线损测量结果，驱动映射未启动", self.logs)

    def test_missing_input_or_rejected_dialog_does_not_start(self):
        self._select_cable_loss()
        self.page._run_provider = lambda: None
        self.page.start_measurement()
        self.assertEqual(self.controller.calls, [])
        self.page._run_provider = lambda: type(
            "LegacyRun", (), {"run_id": "legacy", "run_repository": object()}
        )()
        self.page.start_measurement()
        self.assertEqual(self.controller.calls, [])
        self.page._run_provider = lambda: self.run
        self.page.start_measurement()
        self.assertEqual(len(self.wiring_dialogs), 1)
        self._reject_wiring()
        self.assertEqual(self.controller.calls, [])
        self.assertFalse(self.page._page_session.snapshot().confirmation_pending)

    def test_the_wiring_dialog_return_goes_through_the_shared_session(self):
        self._select_cable_loss()
        self.page.start_measurement()
        wiring = self.page._wiring
        self.assertIsNotNone(wiring)
        self.assertIs(wiring.token, self.page._page_session.confirmation_token)
        adapter = self.page.quick_controls.adapter
        self.assertFalse(adapter.canStart)
        self.assertFalse(adapter.canStop)
        self.assertFalse(adapter.canLoad)
        self.assertEqual(adapter.statusText, "等待确认路径 1 接线")
        self._reject_wiring()
        self.assertIsNone(self.page._wiring)
        self.assertEqual(self.controller.calls, [])

    def test_accepted_start_counts_match_the_shared_session_and_controller(self):
        self._select_cable_loss()
        self.page.start_measurement()
        self._accept_wiring()
        snapshot = self.page._page_session.snapshot()
        self.assertEqual((snapshot.start_confirmations, snapshot.start_commits), (1, 1))
        self.assertEqual([call[0] for call in self.controller.calls], ["start"])

    def test_a_late_confirmation_for_a_replaced_run_does_not_start(self):
        self._select_cable_loss()
        self.page.start_measurement()
        wiring = self.page._wiring
        # 同一个 run_id 换成新实例也算换运行：确认期间冻结的对象才是本次启动的运行。
        self.run = type(self.run)()
        self.page._finish_wiring(wiring, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(self.page._page_session.snapshot().start_commits, 0)

    def test_rebinding_the_controller_voids_an_open_confirmation(self):
        self._select_cable_loss()
        self.page.start_measurement()
        wiring = self.page._wiring
        replacement = Controller()
        self.page.bind_controller(replacement)
        self.page._finish_wiring(wiring, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(replacement.calls, [])
        self.assertIsNone(self.page._wiring)

    def test_an_active_run_invalidates_the_open_confirmation(self):
        self._select_cable_loss()
        self.page.start_measurement()
        state = type("State", (), {
            "kind": MeasurementKind.CABLE_LOSS,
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
        self._select_cable_loss()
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
            "kind": MeasurementKind.DRIVER_MAPPING,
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
        self._select_cable_loss()
        self.page.update_realtime({
            "frequency": "2.4",
            "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
        })

        def launch(_command):
            self.controller.signals.data_update.emit({
                "frequency": "3.5",
                "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
            })
            self.controller.signals.error.emit("启动被拒绝")
            return False

        self.controller.start_driver_mapping = launch
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(self.page._frequency_list, ["2.4"])
        self.assertEqual(self.clears, [])
        self.assertEqual(self.errors, ["启动被拒绝"])
        self.assertEqual(self.page._page_session.snapshot().start_commits, 0)

    def test_a_synchronous_result_is_replayed_once_for_an_accepted_start(self):
        self._select_cable_loss()
        self.page.update_realtime({
            "frequency": "2.4",
            "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
        })

        def launch(_command):
            self.controller.signals.data_update.emit({
                "frequency": "3.5",
                "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
            })
            self.controller.signals.finished.emit()
            return True

        self.controller.start_driver_mapping = launch
        self.page.start_measurement()
        self._accept_wiring()
        self.assertEqual(self.page._frequency_list, ["3.5"])
        self.assertEqual(self.clears, [True])
        self.assertEqual(self.page._page_session.snapshot().start_commits, 1)


    def test_filmstrip_tracks_measured_frequencies_and_selects_on_click(self):
        self.controller.signals.data_update.emit({
            "frequency": "1.0", "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
        })
        self.controller.signals.data_update.emit({
            "frequency": "2.0", "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
        })
        plot = self.page.driver_plot_widget

        self.assertEqual(plot.frequency_rows[-1], ((1.0, 2.0), 1))

        plot.frequency_selected.emit(1.0)

        self.assertEqual(self.page.realtime_buffer.current_index, 0)
        self.assertEqual(plot.updated[-1]["frequency"], 1.0)
        self.assertEqual(self.page.readout.frequency_text(), "1.0")

    def test_data_from_another_measurement_stage_does_not_create_frequency_chips(self):
        self.controller.state = type(
            "State", (), {"kind": MeasurementKind.CABLE_LOSS, "is_active": True}
        )()

        self.controller.signals.data_update.emit(
            {"frequency": "1.0", "sweep_data": {"input_power_sg": [-10]}}
        )

        self.assertEqual(self.page.realtime_buffer.frequencies, [])
        self.assertEqual(self.page.driver_plot_widget.frequency_rows, [])

    def test_new_frequency_does_not_steal_a_pinned_completed_frequency(self):
        # 用户点了历史的 1.0 频点后，1.2 到达时画面必须继续停在 1.0。
        emit = self.controller.signals.data_update.emit
        emit(
            {
                "frequency": "1.0",
                "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
            }
        )
        emit(
            {
                "frequency": "1.1",
                "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
            }
        )
        plot = self.page.driver_plot_widget

        plot.frequency_selected.emit(1.0)
        updated = len(plot.updated)
        emit(
            {
                "frequency": "1.2",
                "sweep_data": {"input_power_sg": [-8], "output_power_driver": [4]},
            }
        )

        self.assertEqual(self.page.realtime_buffer.current().get("frequency"), 1.0)
        self.assertEqual(plot.frequency_rows[-1], ((1.0, 1.1, 1.2), 0))
        self.assertEqual(
            len(plot.updated), updated, "被固定浏览的频点不能被新到达的频点重画"
        )
        self.assertEqual(self.page.readout.frequency_text(), "1.0")

    def test_clicking_latest_frequency_resumes_following_new_frequency(self):
        emit = self.controller.signals.data_update.emit
        emit(
            {
                "frequency": "1.0",
                "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
            }
        )
        emit(
            {
                "frequency": "1.1",
                "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
            }
        )
        plot = self.page.driver_plot_widget

        plot.frequency_selected.emit(1.1)
        self.assertFalse(self.page.realtime_buffer.user_browsing)
        updated = len(plot.updated)

        emit(
            {
                "frequency": "1.2",
                "sweep_data": {"input_power_sg": [-8], "output_power_driver": [4]},
            }
        )

        self.assertEqual(self.page.realtime_buffer.current().get("frequency"), 1.2)
        self.assertEqual(len(plot.updated), updated + 1)
        self.assertEqual(plot.updated[-1]["frequency"], "1.2")
        self.assertEqual(self.page.readout.frequency_text(), "1.2")

    def test_pinned_frequency_still_refreshes_when_its_own_data_changes(self):
        emit = self.controller.signals.data_update.emit
        emit(
            {
                "frequency": "1.0",
                "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
            }
        )
        emit(
            {
                "frequency": "1.1",
                "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
            }
        )
        plot = self.page.driver_plot_widget
        plot.frequency_selected.emit(1.0)
        updated = len(plot.updated)

        emit(
            {
                "frequency": "1.0",
                "sweep_data": {
                    "input_power_sg": [-10, -9],
                    "output_power_driver": [2, 3],
                },
            }
        )

        self.assertEqual(len(plot.updated), updated + 1)
        self.assertEqual(plot.updated[-1]["frequency"], 1.0)
        self.assertEqual(self.page.readout.frequency_text(), "1.0")

    def test_readout_follows_current_frequency_and_power(self):
        self.controller.signals.data_update.emit({
            "frequency": "1.0",
            "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
        })
        self.controller.signals.data_update.emit({
            "frequency": "2.0",
            "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
        })

        readout = self.page.readout

        self.assertEqual(readout.frequency_text(), "2.0")
        self.assertEqual(readout.unit_text(), "GHz")
        self.assertEqual(
            [metric.value for metric in readout.metrics()],
            ["-9.0", "3.0", "1", "2"],
        )

    def test_power_mapping_is_converted_to_plot_display_model(self):
        self.controller.signals.data_update.emit({
            "frequency": "1.0", "sweep_data": {"input_power_sg": [-10], "output_power_driver": [2]},
        })
        self.controller.signals.data_update.emit({
            "frequency": "2.0", "sweep_data": {"input_power_sg": [-9], "output_power_driver": [3]},
        })
        reference = type(
            "Reference", (), {
                "kind": MeasurementKind.DRIVER_MAPPING,
                "value": DriverPowerMappingMeasurementResult(
                    run_id="run-driver",
                    status=MeasurementStatus.COMPLETED,
                    raw_points=(
                        DriverMappingRawPoint(
                            frequency_ghz="3.0",
                            source_power_dbm=-8.0,
                            driver_output_power_dbm=4.0,
                        ),
                    ),
                ),
            }
        )()
        self.controller.signals.result.emit(reference)
        self.assertEqual(self.page._frequency_list, ["1.0", "2.0", "3.0"])
        self.assertEqual(self.page.driver_plot_widget.updated[-1]["frequency"], "3.0")
        self.assertEqual(
            self.page.driver_plot_widget.updated[-1]["sweep_data"]["output_power_driver"], [4.0]
        )
        self.assertEqual(
            self.page.driver_plot_widget.updated[-1]["sweep_data"]["gain"], [12.0]
        )
        self.assertEqual(self.realtime[-1]["frequency"], "3.0")

    def test_invalid_result_rows_are_reported_and_skipped(self):
        reference = type(
            "Reference", (), {
                "kind": MeasurementKind.DRIVER_MAPPING,
                "value": DriverMappingPageResultState(
                    rows=({"frequency": "1.0", "input_power": "bad", "output_power": None},)
                ),
            }
        )()
        self.controller.signals.result.emit(reference)
        self.assertEqual(self.page._frequency_list, [])
        self.assertEqual(len(self.errors), 1)

    def _formal_result(self, *points):
        return DriverPowerMappingMeasurementResult(
            run_id="run-driver",
            status=MeasurementStatus.COMPLETED,
            raw_points=points,
        )

    def _emit_formal(self, result):
        reference = type(
            "Reference", (), {
                "kind": MeasurementKind.DRIVER_MAPPING,
                "value": result,
            }
        )()
        self.controller.signals.result.emit(reference)

    def test_legacy_page_rows_are_normalized_and_displayed(self):
        reference = type(
            "Reference", (), {
                "kind": MeasurementKind.DRIVER_MAPPING,
                "value": DriverMappingPageResultState(
                    rows=(
                        {"frequency": "2.4", "input_power": "-20", "output_power": "-10"},
                        {"frequency": "2.4", "input_power": -15, "output_power": -4},
                    )
                ),
            }
        )()
        self.controller.signals.result.emit(reference)
        self.assertEqual(self.page._frequency_list, ["2.4"])
        sweep = self.page.realtime_buffer.data["2.4"]["sweep_data"]
        self.assertEqual(sweep["input_power_sg"], [-20.0, -15.0])
        self.assertEqual(sweep["output_power_driver"], [-10.0, -4.0])
        self.assertEqual(sweep["gain"], [10.0, 11.0])

    def test_a_duplicate_result_event_does_not_append_a_second_power_point(self):
        result = self._formal_result(
            DriverMappingRawPoint(frequency_ghz="2.4", source_power_dbm=-20, driver_output_power_dbm=-10),
            DriverMappingRawPoint(frequency_ghz="2.4", source_power_dbm=-15, driver_output_power_dbm=-4),
        )
        self._emit_formal(result)
        updates = len(self.page.driver_plot_widget.updated)
        self._emit_formal(result)
        sweep = self.page.realtime_buffer.data["2.4"]["sweep_data"]
        self.assertEqual(sweep["input_power_sg"], [-20.0, -15.0])
        self.assertEqual(sweep["gain"], [10.0, 11.0])
        self.assertEqual(len(self.page.driver_plot_widget.updated), updates)

    def test_formal_result_with_unit_bearing_frequency_matches_the_shared_form(self):
        self._emit_formal(self._formal_result(
            DriverMappingRawPoint(frequency_ghz="2400 MHz", source_power_dbm=-20, driver_output_power_dbm=-10),
        ))
        self.assertEqual(self.page._frequency_list, ["2.4"])
        sweep = self.page.realtime_buffer.data["2.4"]["sweep_data"]
        self.assertEqual(sweep["input_power_sg"], [-20.0])
        self.assertEqual(sweep["gain"], [10.0])

    def test_a_result_merges_with_live_points_without_duplicating_them(self):
        self.page.update_realtime({
            "frequency": "2.4",
            "sweep_data": {"input_power_sg": [-20.0], "output_power_driver": [-10.0]},
        })
        self._emit_formal(self._formal_result(
            DriverMappingRawPoint(frequency_ghz="2.4", source_power_dbm=-20, driver_output_power_dbm=-10),
            DriverMappingRawPoint(frequency_ghz="2.4", source_power_dbm=-15, driver_output_power_dbm=-4),
        ))
        sweep = self.page.realtime_buffer.data["2.4"]["sweep_data"]
        self.assertEqual(sweep["input_power_sg"], [-20.0, -15.0])
        self.assertEqual(sweep["output_power_driver"], [-10.0, -4.0])
        self.assertEqual(sweep["gain"], [10.0, 11.0])

    def test_a_result_does_not_steal_a_pinned_frequency(self):
        emit = self.controller.signals.data_update.emit
        for frequency in ("1.0", "2.0"):
            emit({
                "frequency": frequency,
                "sweep_data": {"input_power_sg": [-10.0], "output_power_driver": [2.0]},
            })
        self.page.select_frequency("1.0")
        self._emit_formal(self._formal_result(
            DriverMappingRawPoint(frequency_ghz="2.0", source_power_dbm=-9, driver_output_power_dbm=3),
        ))
        self.assertTrue(self.page.realtime_buffer.user_browsing)
        self.assertEqual(self.page.realtime_buffer.current()["frequency"], 1.0)
        self.assertEqual(self.page.readout.frequency_text(), "1.0")


    def test_stop_error_and_finished_update_page_state(self):
        self.controller.signals.state_changed.emit(
            type("State", (), {"kind": MeasurementKind.DRIVER_MAPPING, "is_active": True})()
        )
        self.assertFalse(self.page.driver_mapping_btn.isEnabled())
        self.assertTrue(self.page.driver_stop_btn.isEnabled())
        self.page.stop_measurement()
        self.assertEqual(self.controller.calls, [("stop",)])
        self.controller.signals.stopped.emit("用户停止")
        self.assertIn("停止原因：用户停止", "\n".join(self.logs))
        self.controller.signals.error.emit("测量失败")
        self.assertEqual(self.errors, ["测量失败"])
        self.controller.state = type(
            "State", (), {
                "kind": MeasurementKind.DRIVER_MAPPING, "is_active": False,
                "status": MeasurementStatus.COMPLETED,
            }
        )()
        self.controller.worker = object()
        self.controller.signals.state_changed.emit(self.controller.state)
        self.controller.signals.finished.emit()
        # 收尾窗口内开始/停止仍关闭；thread_finished 后开始恢复。
        self.assertFalse(self.page.driver_mapping_btn.isEnabled())
        self.assertFalse(self.page.driver_stop_btn.isEnabled())
        self.controller.worker = None
        self.controller.signals.thread_finished.emit()
        self.assertTrue(self.page.driver_mapping_btn.isEnabled())
        self.assertFalse(self.page.driver_stop_btn.isEnabled())
        self.assertTrue(self.page.driver_mapping_btn.isEnabled())
        self.assertFalse(self.page.driver_stop_btn.isEnabled())


    def test_other_measurement_terminal_events_are_ignored(self):
        self.controller.state = type(
            "State", (), {"kind": MeasurementKind.AMPLIFIER, "is_active": True}
        )()
        self.controller.signals.error.emit("其他测量失败")
        self.controller.signals.stopped.emit("其他测量停止")
        self.controller.signals.finished.emit()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.logs, [])

    def test_repeated_start_is_rejected_before_preparation(self):
        self._select_cable_loss()
        self.controller.state = type(
            "State", (), {"kind": MeasurementKind.DRIVER_MAPPING, "is_active": True}
        )()
        self.page.start_measurement()
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(self.prepared, [])
        self.assertIn("已有测量正在运行", self.logs)

    def test_load_button_only_emits_the_selection_request(self):
        requests = []
        self.page.load_cable_loss_requested.connect(lambda: requests.append(True))
        self.page.load_data_btn.click()
        self.assertEqual(requests, [True])

    def test_loaded_cable_loss_is_visible_in_the_load_tooltip(self):
        filename = "20261111T010203Z_a1b2c3d4.json"
        created_at = "2026-11-11T01:02:03+00:00"
        self._select_cable_loss(filename, created_at)

        selection = self.page.cable_loss_selection
        self.assertIsNotNone(selection)
        self.assertEqual(selection.path, f"test_results/cable_loss/{filename}")
        self.assertEqual(selection.filename, filename)
        self.assertEqual(selection.created_at, created_at)
        tooltip = self.page.load_data_btn.toolTip()
        self.assertIn(filename, tooltip)
        self.assertIn(created_at, tooltip)
        self.assertIn(f"已选择驱动映射线损测量结果：{filename}", self.logs[-1])

    def test_selection_survives_page_switch_and_can_be_replaced(self):
        self._select_cable_loss("first.json", "2026-11-11T01:02:03+00:00")
        self.page.on_deactivated()
        self.page.on_activated()
        self.assertEqual(self.page.cable_loss_selection.filename, "first.json")

        self._select_cable_loss("second.json", "2026-11-12T04:05:06+00:00")
        self.assertEqual(self.page.cable_loss_selection.filename, "second.json")
        self.assertIn("second.json", self.page.load_data_btn.toolTip())

    def test_without_a_selection_the_tooltip_prompts_for_cable_loss(self):
        self.assertIsNone(self.page.cable_loss_selection)
        self.assertIn("未选择", self.page.load_data_btn.toolTip())


    def test_left_column_holds_controls_and_plot_takes_the_right(self):
        from PySide6.QtWidgets import QFrame

        page = self.page
        page.resize(1400, 800)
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
        self.assertIs(page.driver_plot_widget.parentWidget(), result)
        page.close()







    def test_start_and_stop_share_a_row_and_load_sits_left_of_the_diagram(self):
        page = self.page
        page.resize(1200, 800)
        page.show()
        self.app.processEvents()
        start = page.driver_mapping_btn
        stop = page.driver_stop_btn
        self.assertEqual(start.geometry().top(), stop.geometry().top())
        self.assertLess(start.geometry().left(), stop.geometry().left())
        load = page.load_data_btn
        diagram = page.show_driver_diagram_btn
        self.assertEqual(load.geometry().top(), diagram.geometry().top())
        self.assertLess(load.geometry().left(), diagram.geometry().left())
        self.assertGreater(load.geometry().top(), start.geometry().top())
        self.assertEqual(load.geometry().width(), diagram.geometry().width())
        page.close()

    def test_control_surface_holds_only_the_two_action_rows(self):
        root = self.page.quick_controls.rootObject()
        self.assertIsNotNone(root.findChild(QObject, "startCableLoss"))
        self.assertIsNotNone(root.findChild(QObject, "stopCableLoss"))
        self.assertIsNotNone(root.findChild(QObject, "loadCableLoss"))
        self.assertIsNotNone(root.findChild(QObject, "viewCableDiagram"))
        self.assertFalse(hasattr(self.page, "cable_loss_source_label"))

    def test_view_opens_a_read_only_diagram_and_start_keeps_the_confirmation(self):
        """查看只表达查看意图；启动确认是另一个操作，两条路径不共用同一个入口。"""
        self.page.show_connection_diagram()
        self.assertEqual(self.dialog_types, ["driver_mapping_view"])
        self._select_cable_loss()
        self.page.start_measurement()
        self.assertEqual(self.dialog_types, ["driver_mapping_view", "driver_mapping"])
        self._reject_wiring()
        self.assertIsNone(self.page._wiring)

    def test_result_surface_wraps_the_plot(self):
        from PySide6.QtWidgets import QFrame

        result = self.page.findChild(QFrame, "measurementResultSurface")
        self.assertIs(self.page.driver_plot_widget.parentWidget(), result)
        captions = [
            label.text()
            for label in result.findChildren(QLabel)
            if label.property("role") == "sectionCaption"
        ]
        self.assertEqual(captions, ["测量结果"])

    def test_plot_requests_only_input_output_and_gain_panels(self):
        """驱动映射没有效率与 DC 功耗数据：不给绘图控件请求这两张空图。"""
        self.assertEqual(
            self.page.driver_plot_widget.panels,
            [("input_output", "gain")],
        )



    def test_browsing_back_updates_the_readout_without_a_new_headline(self):
        for frequency in ("2.4", "3.5"):
            self.page.update_realtime({"frequency": frequency})
        events = []
        self.page.stage_summary_changed.connect(lambda: events.append(True))

        self.page.previous_frequency()

        self.assertEqual(self.page.readout.frequency_text(), "2.4")
        self.assertEqual(events, [], "频点数没变，阶段条摘要不需要重发")

    def test_run_console_waits_for_the_cable_loss_input(self):
        console = self.page.console

        self.assertEqual(console.run_time_text(), "已连接运行")
        self.assertEqual(console.run_id_tooltip(), "run-driver")
        self.assertIs(console.check_state("执行会话"), CheckState.READY)
        self.assertIs(console.check_state("线损结果"), CheckState.WAITING)
        self.assertIs(console.check_state("接线确认"), CheckState.OPTIONAL)
        self.assertIs(console.check_state("结果归档"), CheckState.WAITING)

    def test_selecting_a_cable_loss_turns_the_console_check_ready(self):
        self._select_cable_loss()

        console = self.page.console
        self.assertIs(console.check_state("线损结果"), CheckState.READY)
        self.assertIn("线损结果", [check.label for check in console.checks()])

    def test_console_follows_a_reconnected_run_on_activation(self):
        self.run = type("PreparedRun", (), {
            "run_id": "run-driver-2", "run_repository": object(),
            "run_directory": "runs/run-driver-2",
            "hardware_connection_path": lambda self: None,
        })()

        self.page.on_activated()

        self.assertEqual(self.page.console.run_time_text(), "已连接运行")
        self.assertEqual(
            self.page.console.run_id_tooltip(), "run-driver-2"
        )




if __name__ == "__main__":
    unittest.main()
