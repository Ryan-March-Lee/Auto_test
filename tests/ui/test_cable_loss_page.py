"""线损页的离屏行为：图代替格、总览带累计统计、阶段摘要与来源行。

页面用假绘图控件记录被推入的曲线数据，测试直接断言“页面已经显示的数据”，
不依赖 matplotlib 渲染细节；绘图控件本身的渲染行为由
``tests/ui/test_realtime_plot.py`` 覆盖。
"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from application.dto import CableLossMeasurementResult, CableLossRow
from presentation.qt.cable_loss_page import CableLossPage
from presentation.qt.cable_loss_projection import CableLossResults
from presentation.qt.measurement_console_model import CheckState
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_controls import MeasurementAction
from presentation.qt.measurement_state import (
    MeasurementKind,
    MeasurementResultReference,
    MeasurementStatus,
)
from presentation.qt.plot_figure import CABLE_LOSS_PANELS
from presentation.qt.stage_summary import NOT_STARTED
from tests.support.quick_controls import click_quick_control, quick_control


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
            "stopped", "error", "step_pause", "rejected", "state_changed",
            "archival",
        ):
            setattr(self, name, Signal())


class Controller:
    def __init__(self):
        self.signals = Signals()
        self.calls = []
        self.current_worker = None
        self.state = type("State", (), {"kind": None, "status": MeasurementStatus.IDLE, "is_active": False})()

    def start_cable_loss(self, command):
        self.calls.append(("start", command))
        return True

    def stop(self):
        self.calls.append(("stop",))
        return True

    def continue_cable_loss_stage2(self):
        self.calls.append(("continue",))
        return True


class Dialog:
    def __init__(self, result):
        self.result = result

    def exec(self):
        return self.result


class Plot(QWidget):
    """记录页面推入的曲线数据与清空次数，代替真实 matplotlib 控件。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.updates = []
        self.clear_calls = 0
        self.panels = None

    def set_panels(self, panels):
        self.panels = tuple(panels)

    def update_plot(self, data):
        self.updates.append(data)

    def clear_plots(self):
        self.clear_calls += 1

    def latest_series(self):
        return self.updates[-1]["series"] if self.updates else {}


class CableLossPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.controller = Controller()
        self.dialog_results = [QDialog.Accepted]
        self.dialog_types = []
        self.wiring_dialogs = []
        self.driver_enabled = True

        def dialog_factory(diagram_type, _parent):
            self.dialog_types.append(diagram_type)
            return Dialog(self.dialog_results.pop(0))

        def wiring_dialog_factory(diagram_type, parent):
            self.dialog_types.append(diagram_type)
            dialog = QDialog(parent)
            self.wiring_dialogs.append(dialog)
            return dialog

        self.logs = []
        self.errors = []
        self.run = type("PreparedRun", (), {
            "run_id": "run-cable-loss", "run_repository": object(),
            "run_directory": "runs/run-cable-loss",
            "hardware_connection_path": lambda self: None,
        })()
        self.page = CableLossPage(
            config_path_provider=lambda: "config.json",
            run_provider=lambda: self.run,
            driver_mode_provider=lambda: self.driver_enabled,
            connection_dialog_factory=dialog_factory,
            wiring_dialog_factory=wiring_dialog_factory,
            plot_widget_factory=lambda parent: Plot(parent),
            log_callback=self.logs.append,
            error_callback=self.errors.append,
            archival_run_id_provider=lambda: self.run.run_id,
        )
        self.page.bind_controller(self.controller)
        self.addCleanup(_destroy_widget, self.page)

        self.assertEqual(quick_control(self.page.quick_controls, "startCableLoss").property("text"), "开始测试")
        self.assertFalse(self.page.quick_controls.adapter.canStop)
        self.assertFalse(hasattr(self.page, "stage2_measurement_btn"))
        self.assertFalse(hasattr(self.page, "cable_loss_table"))
        self.assertEqual(self.page.cable_loss_plot.panels, CABLE_LOSS_PANELS)

    def test_start_is_forwarded_as_measurement_command(self):
        self.page.start_measurement()
        self.page.start_measurement()
        self.assertEqual(self.dialog_types, ["cable_loss_path1"])
        self.assertFalse(self.page.quick_controls.adapter.canStart)
        self.assertEqual(self.controller.calls, [])
        pending = self.page._pending_wiring
        self.wiring_dialogs[-1].accept()
        self.page._finish_wiring(pending, QDialog.Accepted)
        self.assertEqual(len(self.controller.calls), 1)

        self.assertEqual(self.controller.calls[0][0], "start")
        command = self.controller.calls[0][1]
        self.assertIsInstance(command, MeasurementCommand)
        self.assertEqual(command.config_path, "config.json")
        self.assertIs(command.prepared_run, self.run)

    def test_legacy_run_does_not_start_measurement(self):
        self.page._run_provider = lambda: type(
            "LegacyRun", (), {"run_id": "legacy", "run_repository": object()}
        )()
        self.page.start_measurement()
        self.assertEqual(self.controller.calls, [])

    def test_start_is_keyboard_accessible(self):
        self.page.show()
        self.app.processEvents()
        host = self.page.quick_controls
        host.setFocus()
        quick_control(host, "startCableLoss").forceActiveFocus()
        QTest.keyClick(host, Qt.Key.Key_Return)
        self.assertEqual(self.dialog_types, ["cable_loss_path1"])
        self.wiring_dialogs[-1].reject()
        self.assertEqual(self.controller.calls, [])

    def test_pending_start_cannot_follow_a_replaced_run_or_controller(self):
        self.page.start_measurement()
        # Even replacing a run with the same display ID must require confirmation again.
        self.run = type(self.run)()
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.controller.calls, [])

        self.page.start_measurement()
        pending = self.page._pending_wiring
        replacement = Controller()
        self.page.bind_controller(replacement)
        self.page._finish_wiring(pending, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [])
        self.assertEqual(replacement.calls, [])

    def test_window_shutdown_invalidates_a_late_wiring_confirmation(self):
        self.page.start_measurement()
        pending = self.page._pending_wiring
        self.assertIsNotNone(pending)

        self.page.invalidate_wiring(stop_waiting=False)
        self.page._finish_wiring(pending, QDialog.Accepted)

        self.assertIsNone(self.page._pending_wiring)
        self.assertEqual(self.controller.calls, [])

    def test_pending_continue_cannot_target_a_new_worker_or_closed_page(self):
        self.controller.state = type("State", (), {
            "kind": MeasurementKind.CABLE_LOSS,
            "status": MeasurementStatus.WAITING_FOR_CONTINUE,
        })()
        self.controller.current_worker = object()
        self.controller.signals.step_pause.emit("请重新接线")
        self.controller.current_worker = object()
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.controller.calls, [])

        self.controller.signals.step_pause.emit("请重新接线")
        pending = self.page._pending_wiring
        self.page.close()
        self.page._finish_wiring(pending, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [("stop",)])

    def test_rebinding_stops_the_original_waiting_worker_once(self):
        self.controller.state.kind = MeasurementKind.CABLE_LOSS
        self.controller.state.status = MeasurementStatus.WAITING_FOR_CONTINUE
        self.controller.current_worker = object()
        self.controller.signals.step_pause.emit("请重新接线")
        pending = self.page._pending_wiring
        replacement = Controller()
        self.page.bind_controller(replacement)
        self.page._finish_wiring(pending, QDialog.Accepted)
        self.assertEqual(self.controller.calls, [("stop",)])
        self.assertEqual(replacement.calls, [])

    def test_plot_failure_does_not_block_wiring_or_terminal_feedback(self):
        self.controller.state.kind = MeasurementKind.CABLE_LOSS
        self.controller.state.status = MeasurementStatus.WAITING_FOR_CONTINUE
        self.controller.current_worker = object()

        def fail():
            raise RuntimeError("frame failed")

        self.page.cable_loss_plot.flush_pending = fail
        with self.assertLogs("presentation.qt.cable_loss_page", level="ERROR"):
            self.controller.signals.step_pause.emit("请重新接线")
            self.wiring_dialogs[-1].accept()
            self.controller.signals.error.emit("测量故障")
        self.assertEqual(self.controller.calls, [("continue",)])
        self.assertEqual(self.errors, ["测量故障"])

    def test_rejected_start_preserves_previous_result_and_accepted_start_keeps_first_point(self):
        self.page.update_realtime({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})
        self.page._set_source_filename("prior.json")

        def launch(accepted):
            self.controller.signals.data_update.emit({"frequency": 3.5, "cable_losses": {"cable1": 2.0}})
            return accepted

        self.controller.start_cable_loss = lambda _command: launch(False)
        self.page.start_measurement()
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.page.cable_loss_plot.latest_series()["cable1"], ([2.4], [1.0]))
        self.assertIn("prior.json", self.page.cable_loss_source_label.text())

        self.controller.start_cable_loss = lambda _command: launch(True)
        self.page.start_measurement()
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.page.cable_loss_plot.latest_series()["cable1"], ([3.5], [2.0]))
        self.assertFalse(self.page.cable_loss_source_label.text())

    def test_synchronous_terminal_events_replay_once_after_an_accepted_start(self):
        self.page.update_realtime({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})

        def launch():
            self.controller.signals.data_update.emit({"frequency": 3.5, "cable_losses": {"cable1": 2.0}})
            self.controller.signals.finished.emit()
            return True

        self.controller.start_cable_loss = lambda _command: launch()
        self.page.start_measurement()
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.page.point_count(), 1)
        self.assertEqual(self.page.cable_loss_plot.latest_series()["cable1"], ([3.5], [2.0]))
        self.assertEqual(self.errors, [])

    def test_synchronous_error_during_a_rejected_start_reaches_the_error_channel(self):
        self.page.update_realtime({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})
        self.page._set_source_filename("prior.json")

        def launch():
            self.controller.signals.error.emit("同步启动失败")
            return False

        self.controller.start_cable_loss = lambda _command: launch()
        self.page.start_measurement()
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.errors, ["同步启动失败"])
        self.assertEqual(self.page.cable_loss_plot.latest_series()["cable1"], ([2.4], [1.0]))
        self.assertIn("prior.json", self.page.cable_loss_source_label.text())
        self.assertNotIn("线损测量未能启动，未开始测量", self.logs)

    def test_realtime_and_structured_result_fill_the_same_frequency_point(self):
        """实时与结构化结果按频率合并：同一频点的四条线缆进入同一组曲线点。"""
        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.234},
        })
        reference = MeasurementResultReference(
            "result-1",
            MeasurementKind.CABLE_LOSS,
            CableLossMeasurementResult(
                run_id="run-cable-loss",
                status=MeasurementStatus.COMPLETED,
                points=(
                    CableLossRow(
                        frequency_ghz="2.4", cable_losses={"cable2": 2.345}
                    ),
                ),
            ),
        )
        self.controller.signals.result.emit(reference)

        self.assertEqual(self.page.point_count(), 1)
        series = self.page.cable_loss_plot.latest_series()
        self.assertEqual(series["cable1"], ([2.4], [1.234]))
        self.assertEqual(series["cable2"], ([2.4], [2.345]))
        self.assertEqual(series["cable3"], ([], []))
        self.assertEqual(series["cable4"], ([], []))

    def test_plot_grows_one_curve_per_frequency(self):
        for frequency, loss in ((2.4, 1.0), (2.5, 1.2)):
            self.controller.signals.data_update.emit({
                "frequency": frequency,
                "cable_losses": {"cable1": loss},
            })

        series = self.page.cable_loss_plot.latest_series()

        self.assertEqual(series["cable1"], ([2.4, 2.5], [1.0, 1.2]))
        self.assertEqual(self.page.point_count(), 2)

    def test_same_frequency_updates_in_place(self):
        for loss in (1.0, 1.5):
            self.controller.signals.data_update.emit({
                "frequency": "2.4",
                "cable_losses": {"cable1": loss},
            })

        self.assertEqual(self.page.point_count(), 1)
        self.assertEqual(
            self.page.cable_loss_plot.latest_series()["cable1"], ([2.4], [1.5])
        )

    def test_pause_accept_continues_and_reject_stops(self):
        self.controller.current_worker = object()
        self.controller.state = type(
            "State", (), {"kind": MeasurementKind.CABLE_LOSS, "status": MeasurementStatus.WAITING_FOR_CONTINUE}
        )()
        self.controller.signals.step_pause.emit("请重新接线")
        self.controller.signals.step_pause.emit("请重新接线")
        self.assertEqual(self.dialog_types, ["cable_loss_path2"])
        self.assertEqual(self.controller.calls, [])
        self.wiring_dialogs[-1].accept()
        self.assertEqual(self.controller.calls, [("continue",)])

        self.controller.signals.step_pause.emit("请重新接线")
        self.wiring_dialogs[-1].close()
        self.assertEqual(self.controller.calls, [("continue",), ("stop",)])

    def test_load_results_requests_window_owned_structured_result(self):
        requests = []
        self.page.load_result_requested.connect(lambda: requests.append(True))
        self.page.show()
        self.app.processEvents()
        click_quick_control(self.page.quick_controls, "loadCableLoss")
        self.assertEqual(requests, [True])
        self.page.show_loaded_result(MeasurementResultReference(
            "loaded-result",
            MeasurementKind.CABLE_LOSS,
            CableLossMeasurementResult(
                run_id="run-cable-loss",
                status=MeasurementStatus.COMPLETED,
                points=(
                    CableLossRow(
                        frequency_ghz="3.5",
                        cable_losses={"cable1": 1.111, "cable4": 4.444},
                    ),
                ),
            ),
            source="result_service",
        ))

        self.assertEqual(self.page.point_count(), 1)
        series = self.page.cable_loss_plot.latest_series()
        self.assertEqual(series["cable1"], ([3.5], [1.111]))
        self.assertEqual(series["cable4"], ([3.5], [4.444]))

    def test_loaded_result_shows_the_selected_source_filename(self):
        self.page.show_loaded_result(
            MeasurementResultReference(
                "loaded-result",
                MeasurementKind.CABLE_LOSS,
                CableLossMeasurementResult(
                    run_id="run-cable-loss",
                    status=MeasurementStatus.COMPLETED,
                    points=(CableLossRow(frequency_ghz="3.5"),),
                ),
                source="stage_result",
            ),
            filename="20261111T010203Z_a1b2c3d4.json",
        )

        self.assertFalse(self.page.cable_loss_source_label.isHidden())
        self.assertIn(
            "20261111T010203Z_a1b2c3d4.json",
            self.page.cable_loss_source_label.text(),
        )

    def test_invalid_loaded_result_preserves_the_current_display(self):
        self.page.show_loaded_result(
            MeasurementResultReference(
                "loaded-result",
                MeasurementKind.CABLE_LOSS,
                CableLossMeasurementResult(
                    run_id="run-cable-loss",
                    status=MeasurementStatus.COMPLETED,
                    points=(CableLossRow(frequency_ghz="3.5", cable_losses={"cable1": 1.5}),),
                ),
                source="stage_result",
            ),
            filename="valid-result.json",
        )

        self.page.show_loaded_result(
            MeasurementResultReference(
                "invalid-result", MeasurementKind.CABLE_LOSS, object(), source="stage_result"
            ),
            filename="invalid-result.json",
        )

        self.assertEqual(self.page.point_count(), 1)
        self.assertEqual(
            self.page.cable_loss_plot.latest_series()["cable1"], ([3.5], [1.5])
        )
        self.assertEqual(self.page.cable_loss_source_label.text(), "来源文件：valid-result.json")
        self.assertIn("不是正式结果模型", self.errors[-1])

    def test_new_measurement_clears_the_selected_source_filename(self):
        self.page.show_loaded_result(
            MeasurementResultReference(
                "loaded-result",
                MeasurementKind.CABLE_LOSS,
                CableLossMeasurementResult(
                    run_id="run-cable-loss",
                    status=MeasurementStatus.COMPLETED,
                    points=(CableLossRow(frequency_ghz="3.5"),),
                ),
                source="stage_result",
            ),
            filename="20261111T010203Z_a1b2c3d4.json",
        )

        self.page.clear_results()

        self.assertTrue(self.page.cable_loss_source_label.isHidden())
        self.assertEqual(self.page.cable_loss_source_label.text(), "")

    def test_non_formal_result_is_reported_and_not_displayed(self):
        self.page.show_loaded_result(MeasurementResultReference(
            "legacy-result",
            MeasurementKind.CABLE_LOSS,
            {"cable_losses": {"3.5": {"cable1": 1.111}}},
            source="result_service",
        ))

        self.assertEqual(self.page.point_count(), 0)
        self.assertEqual(self.errors, ["线损测量结果不是正式结果模型，无法显示"])

    def test_connection_diagram_button_lives_in_measurement_controls(self):
        """接线说明只剩一个连接图入口：页面上不再有线路文字。"""
        from PySide6.QtWidgets import QFrame, QGroupBox, QTextEdit

        self.assertEqual(self.page.findChildren(QGroupBox), [])
        control = self.page.findChild(QFrame, "measurementSurface")
        self.assertIsNotNone(control)
        self.assertIs(
            self.page.quick_controls.parentWidget(), control
        )
        self.assertFalse(hasattr(self.page, "show_path1_btn"))
        self.assertFalse(hasattr(self.page, "show_path2_btn"))
        self.assertEqual(self.page.findChildren(QTextEdit), [])

    def test_start_and_stop_share_a_row_and_load_sits_left_of_the_diagram(self):
        page = self.page
        page.resize(1200, 800)
        page.show()
        self.app.processEvents()
        start = quick_control(page.quick_controls, "startCableLoss")
        stop = quick_control(page.quick_controls, "stopCableLoss")
        load = quick_control(page.quick_controls, "loadCableLoss")
        diagram = quick_control(page.quick_controls, "viewCableDiagram")
        self.assertEqual(start.y(), stop.y())
        self.assertLess(start.x(), stop.x())
        self.assertEqual(load.y(), diagram.y())
        self.assertLess(load.x(), diagram.x())
        self.assertGreater(load.y(), start.y())
        self.assertAlmostEqual(load.width(), diagram.width(), delta=1)
        page.close()

    def test_result_surface_holds_the_plot_monitor_and_source_label(self):
        from PySide6.QtWidgets import QFrame

        result = self.page.findChild(QFrame, "measurementResultSurface")
        self.assertIs(self.page.cable_loss_plot.parentWidget(), result)
        self.assertIs(self.page.cable_loss_source_label.parentWidget(), result)
        self.assertIs(self.page.cable_loss_monitor.parentWidget(), result)
        self.assertFalse(self.page.cable_loss_plot.isHidden())

    def test_view_diagram_button_opens_the_combined_diagram(self):
        self.page.show()
        self.app.processEvents()
        click_quick_control(self.page.quick_controls, "viewCableDiagram")
        self.assertEqual(self.dialog_types, ["cable_loss_paths"])

    def test_no_driver_uses_three_cables_for_preview_and_path2_confirmation(self):
        self.driver_enabled = False
        self.page.show()
        self.app.processEvents()
        click_quick_control(self.page.quick_controls, "viewCableDiagram")

        self.controller.current_worker = object()
        self.controller.state = type(
            "State", (), {"kind": MeasurementKind.CABLE_LOSS, "status": MeasurementStatus.WAITING_FOR_CONTINUE}
        )()
        self.controller.signals.step_pause.emit("请重新接线")

        self.assertEqual(self.dialog_types, ["cable_loss_paths_no_driver", "cable_loss_path2_no_driver"])

    def test_stage_summary_starts_at_not_started_without_a_fake_zero(self):
        summary = self.page.stage_summary()

        self.assertFalse(summary.has_data)
        self.assertEqual(summary.headline, NOT_STARTED)

    def test_monitor_starts_with_placeholders_for_all_four_cables(self):
        monitor = self.page.cable_loss_monitor

        self.assertEqual(monitor.cell_count(), 4)
        self.assertEqual(
            [monitor.cell(index).name_text() for index in range(4)],
            ["线缆1", "线缆2", "线缆3", "线缆4"],
        )
        for index in range(4):
            self.assertEqual(monitor.value_text(index, "maximum"), "—")

    def test_monitor_only_fills_cables_that_have_measurements(self):
        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.234},
        })

        monitor = self.page.cable_loss_monitor

        self.assertEqual(monitor.value_text(0, "maximum"), "1.234")
        self.assertEqual(monitor.value_text(0, "minimum"), "1.234")
        self.assertEqual(monitor.value_text(0, "average"), "1.234")
        self.assertEqual(monitor.value_text(1, "maximum"), "—")
        self.assertEqual(monitor.value_text(3, "average"), "—")

    def test_monitor_accumulates_max_min_and_average_across_frequencies(self):
        for frequency, loss in (("2.4", 1.0), ("2.5", 1.2), ("3.5", 1.1)):
            self.controller.signals.data_update.emit({
                "frequency": frequency,
                "cable_losses": {"cable1": loss},
            })

        monitor = self.page.cable_loss_monitor

        self.assertEqual(monitor.value_text(0, "maximum"), "1.200")
        self.assertEqual(monitor.value_text(0, "minimum"), "1.000")
        self.assertEqual(monitor.value_text(0, "average"), "1.100")

    def test_monitor_remeasures_a_frequency_instead_of_double_counting_it(self):
        for loss in (1.0, 1.5):
            self.controller.signals.data_update.emit({
                "frequency": "2.4",
                "cable_losses": {"cable1": loss},
            })

        monitor = self.page.cable_loss_monitor

        self.assertEqual(self.page.point_count(), 1)
        self.assertEqual(monitor.value_text(0, "maximum"), "1.500")
        self.assertEqual(monitor.value_text(0, "minimum"), "1.500")
        self.assertEqual(monitor.value_text(0, "average"), "1.500")

    def test_result_summary_reports_the_global_peak_without_repeating_ranges(self):
        for frequency, loss in (("2.4", 1.0), ("2.5", 1.2)):
            self.controller.signals.data_update.emit({
                "frequency": frequency,
                "cable_losses": {"cable1": loss},
            })

        summary = self.page.cable_loss_summary_label

        self.assertFalse(summary.isHidden())
        self.assertIn("2 频点", summary.text())
        self.assertIn("线缆1 峰值 1.200 dB @ 2.5 GHz", summary.text())
        self.assertNotIn(
            "1.000–1.200",
            summary.text(),
            "每条线缆的范围已由顶部总览带给出，底部不再重复",
        )
        self.assertNotIn("条长", summary.text(), "表格的条长说明不该留在图表下面")

    def test_result_summary_hides_with_the_cleared_plot(self):
        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.0},
        })

        self.page.clear_results()

        self.assertTrue(self.page.cable_loss_summary_label.isHidden())

    def test_stage_summary_follows_the_displayed_points(self):
        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.234},
        })
        self.controller.signals.data_update.emit({
            "frequency": "3.5",
            "cable_losses": {"cable2": 2.345},
        })

        summary = self.page.stage_summary()

        self.assertEqual(summary.headline, "2 频点")

    def test_clear_results_empties_the_plot_and_returns_to_not_started(self):
        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.234},
        })

        self.page.clear_results()

        self.assertEqual(self.page.point_count(), 0)
        self.assertEqual(self.page.cable_loss_plot.clear_calls, 1)
        self.assertEqual(self.page.cable_loss_monitor.value_text(0, "maximum"), "—")
        summary = self.page.stage_summary()
        self.assertEqual(summary.headline, NOT_STARTED)

    def test_data_changes_announce_the_stage_summary(self):
        events = []
        self.page.stage_summary_changed.connect(lambda: events.append(True))

        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.234},
        })
        self.page.clear_results()

        self.assertEqual(len(events), 2)

    def test_repeated_frequency_does_not_announce_a_new_headline(self):
        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.0},
        })
        events = []
        self.page.stage_summary_changed.connect(lambda: events.append(True))

        self.controller.signals.data_update.emit({
            "frequency": "2.4",
            "cable_losses": {"cable1": 1.1},
        })

        self.assertEqual(events, [], "频点数没变，阶段条摘要不需要重发")

    def test_batch_result_loading_refreshes_the_summary_once(self):
        events = []
        self.page.stage_summary_changed.connect(lambda: events.append(True))
        reference = MeasurementResultReference(
            "result-batch",
            MeasurementKind.CABLE_LOSS,
            CableLossMeasurementResult(
                run_id="run-batch",
                status=MeasurementStatus.COMPLETED,
                points=(
                    CableLossRow(
                        frequency_ghz="2.4", cable_losses={"cable1": 1.0}
                    ),
                    CableLossRow(
                        frequency_ghz="3.5", cable_losses={"cable1": 2.0}
                    ),
                ),
            ),
        )

        self.controller.signals.result.emit(reference)

        self.assertEqual(len(events), 1, "批量载入只在循环结束后刷新一次")
        self.assertEqual(self.page.stage_summary().headline, "2 频点")
        self.assertEqual(
            self.page.cable_loss_plot.latest_series()["cable1"],
            ([2.4, 3.5], [1.0, 2.0]),
        )

    def test_run_console_shows_the_run_and_the_remaining_prerequisites(self):
        console = self.page.console

        self.assertEqual(console.run_time_text(), "已连接运行")
        self.assertEqual(console.run_id_tooltip(), "run-cable-loss")
        self.assertEqual(console.directory_text(), "未配置")
        self.assertIs(console.check_state("执行会话"), CheckState.READY)
        self.assertIs(console.check_state("接线确认"), CheckState.OPTIONAL)
        self.assertIs(console.check_state("结果归档"), CheckState.WAITING)

    def test_console_follows_a_reconnected_run_on_activation(self):
        self.run = type("PreparedRun", (), {
            "run_id": "run-cable-loss-2", "run_repository": object(),
            "run_directory": "runs/run-cable-loss-2",
            "hardware_connection_path": lambda self: None,
        })()

        self.page.on_activated()

        self.assertEqual(self.page.console.run_time_text(), "已连接运行")
        self.assertEqual(
            self.page.console.run_id_tooltip(), "run-cable-loss-2"
        )

    def test_console_archive_check_turns_ready_when_a_location_is_configured(self):
        self.page._archival_location_provider = (
            lambda run_id, relative: f"runs/{run_id}"
        )

        self.page._refresh_console()

        self.assertEqual(
            self.page.console.directory_text(), "已创建"
        )
        self.assertEqual(
            self.page.console._directory_value.toolTip(), "runs/run-cable-loss"
        )
        self.assertIs(
            self.page.console.check_state("结果归档"), CheckState.READY
        )


class CableLossResultsTests(unittest.TestCase):
    """共享线损结果状态的直接用例：合并、来源、浏览与刷新标记。"""

    def test_same_frequency_merges_without_double_counting(self):
        results = CableLossResults()

        self.assertTrue(results.store({"frequency": "2.4", "cable_losses": {"cable1": 1.0}}))
        self.assertTrue(results.store({"frequency": 2.4, "cable_losses": {"cable2": 2.0}}))

        self.assertEqual(results.point_count, 1)
        self.assertEqual(results.series()["cable1"], ([2.4], [1.0]))
        self.assertEqual(results.series()["cable2"], ([2.4], [2.0]))
        self.assertEqual(results.latest, 2.4)

    def test_invalid_payload_is_not_stored(self):
        results = CableLossResults()

        self.assertFalse(results.store({"frequency": "not-a-frequency", "cable_losses": {"cable1": 1.0}}))
        self.assertFalse(results.store({"frequency": 2.4, "cable_losses": {"cable1": "bad"}}))
        self.assertEqual(results.point_count, 0)

    def test_stats_and_summary_cover_every_measured_frequency(self):
        results = CableLossResults()
        for frequency, loss in ((2.4, 1.0), (2.5, 1.2), (3.5, 1.1)):
            results.store({"frequency": frequency, "cable_losses": {"cable1": loss}})

        stats = results.stats()

        self.assertEqual(stats[0].maximum, 1.2)
        self.assertEqual(stats[0].minimum, 1.0)
        self.assertAlmostEqual(stats[0].average, 1.1)
        self.assertIsNone(stats[1].maximum)
        self.assertIn("3 频点", results.summary())
        self.assertIn("线缆1 峰值 1.200 dB @ 2.5 GHz", results.summary())

    def test_source_is_part_of_the_shared_result_state(self):
        results = CableLossResults()

        self.assertEqual(results.source_text, "")
        results.set_source(" 20261111T010203Z_a1b2c3d4.json ")

        self.assertEqual(results.source_text, "来源文件：20261111T010203Z_a1b2c3d4.json")
        results.clear()
        self.assertEqual(results.source_text, "")

    def test_merge_adds_formal_rows_only_when_the_payload_is_displayable(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})

        self.assertFalse(results.merge(None))
        self.assertEqual(results.point_count, 1)

        self.assertTrue(results.merge((
            {"frequency": 2.4, "cable_losses": {"cable2": 2.0}},
            {"frequency": 3.5, "cable_losses": {"cable1": 3.0}},
        )))
        self.assertEqual(results.point_count, 2)
        self.assertEqual(results.series()["cable2"], ([2.4], [2.0]))
        self.assertEqual(results.series()["cable1"], ([2.4, 3.5], [1.0, 3.0]))
        self.assertEqual(results.latest, 2.4)

    def test_merge_from_an_idle_state_follows_the_highest_frequency(self):
        results = CableLossResults()

        self.assertTrue(results.merge((
            {"frequency": 2.4, "cable_losses": {"cable1": 1.0}},
            {"frequency": 3.5, "cable_losses": {"cable1": 2.0}},
        )))

        self.assertEqual(results.latest, 3.5)
        self.assertEqual(results.snapshot().current_frequency, 3.5)
        self.assertFalse(results.snapshot().browsing)

    def test_load_replaces_the_display_and_records_the_source(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})

        self.assertTrue(results.load(
            ({"frequency": 3.5, "cable_losses": {"cable1": 2.0}},),
            filename="loaded.json",
        ))

        self.assertEqual(results.point_count, 1)
        self.assertEqual(results.series()["cable1"], ([3.5], [2.0]))
        self.assertEqual(results.latest, 3.5)
        self.assertEqual(results.source_text, "来源文件：loaded.json")

    def test_undisplayable_load_preserves_the_previous_display(self):
        results = CableLossResults()
        results.store({"frequency": 3.5, "cable_losses": {"cable1": 2.0}})
        results.set_source("valid.json")

        self.assertFalse(results.load(None, filename="invalid.json"))

        self.assertEqual(results.point_count, 1)
        self.assertEqual(results.series()["cable1"], ([3.5], [2.0]))
        self.assertEqual(results.source_text, "来源文件：valid.json")

    def test_clear_resets_points_source_and_browsing(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})
        results.store({"frequency": 3.5, "cable_losses": {"cable1": 2.0}})
        self.assertTrue(results.select(2.4))
        self.assertEqual(results.selected, 2.4)
        results.set_source("loaded.json")

        results.clear()

        self.assertEqual(results.point_count, 0)
        self.assertIsNone(results.latest)
        self.assertIsNone(results.selected)
        self.assertEqual(results.source_text, "")
        self.assertEqual(results.stats()[0].maximum, None)

    def test_selecting_the_latest_frequency_returns_to_follow(self):
        results = CableLossResults()
        for frequency in (2.4, 2.5, 3.5):
            results.store({"frequency": frequency, "cable_losses": {"cable1": 1.0}})

        self.assertTrue(results.select(2.5))
        self.assertEqual(results.snapshot().current_frequency, 2.5)
        self.assertTrue(results.snapshot().browsing)

        self.assertEqual(results.selected, 2.5)
        self.assertFalse(results.select("missing"))
        self.assertEqual(results.select(3.5), True)
        self.assertIsNone(results.selected)
        self.assertEqual(results.snapshot().current_frequency, 3.5)
        self.assertFalse(results.snapshot().browsing)

    def test_flush_returns_one_snapshot_and_clears_the_pending_marker(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})
        self.assertTrue(results.pending)

        snapshot = results.flush()

        self.assertEqual(snapshot.frequencies, (2.4,))
        self.assertEqual(snapshot.series["cable1"], ([2.4], [1.0]))
        self.assertFalse(results.pending)

        results.follow_latest()
        self.assertTrue(results.pending)


if __name__ == "__main__":
    unittest.main()
