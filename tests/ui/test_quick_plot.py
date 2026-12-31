"""Shared Agg-to-QML plot surface behavior (test mount only; no production Widgets host)."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QSize, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.application_window import load_application_window
from presentation.qt.quick.plot import QuickPlot, _AggPlot
from presentation.qt.quick.theme import quick_theme
from presentation.qt.plot_figure import CABLE_LOSS_PANELS, PlotTargetBand
from tests.support.qml_test_host import QmlTestHost
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import wait_for_quick

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _plot_image_coords(chart, panel, point):
    """面板数据坐标 -> 图表帧内的归一化 (x, y)，与 QML 传给绘图槽的约定一致。"""
    frame = chart._provider.frame
    px, py = panel.axis.transData.transform(point)
    return px / frame.width(), 1 - py / frame.height()


def _plot_scene_position(host, chart, panel, point):
    """面板数据坐标 -> 组件场景坐标，用于把鼠标事件投到对应采样点上。"""
    frame = quick_control(host, "plotFrame")
    px, py = panel.axis.transData.transform(point)
    width, height = frame.property("paintedWidth"), frame.property("paintedHeight")
    return frame.mapToScene(QPointF(
        (frame.width() - width) / 2 + px / chart._provider.frame.width() * width,
        (frame.height() - height) / 2 + (1 - py / chart._provider.frame.height()) * height,
    ))


class _TestPlotHost(QmlTestHost, _AggPlot):
    """Test-only Qt Quick widget mount around the shared plot scheduling mixin."""

    def __init__(self, parent=None, panels=None, *, draw_interval_ms=_AggPlot.DRAW_INTERVAL_MS, zoom_controls=True):
        super().__init__(parent)
        self.setObjectName("quickPlotPanel")
        self.setMinimumSize(480, 370)
        self._setup_frame("plot", draw_interval_ms)
        self.engine().addImageProvider("plot", self._provider)
        self.load_component("PlotFrame.qml", {
            "adapter": self._adapter, "frequencyNavigation": False, "zoomControls": zoom_controls,
        })
        self._init_plot(panels)

    def _frame_size(self):
        height = self.rootObject().property("plotHeight") if self.rootObject() else self.height()
        return max(480, self.width()), max(340, int(height))

    def showEvent(self, event):
        super().showEvent(event)
        self._request_draw()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.invalidate_background()

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, "_timer"):
            self._request_draw()
        return handled


class QuickPlotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _chart(self):
        chart = _TestPlotHost(panels=CABLE_LOSS_PANELS)
        self.addCleanup(destroy_widgets, chart)
        chart.resize(820, 540)
        chart.show()
        chart.update_plot({"series": {"cable1": ([2.4, 3.5], [1.0, 2.0])}})
        chart.flush_pending()
        return chart

    def test_independent_engine_keeps_plot_frames_isolated_and_catches_up_on_show(self):
        first = QuickPlot("first", panels=("cable1",))
        second = QuickPlot("second", panels=("cable1",))
        with TemporaryDirectory() as directory:
            source = Path(directory) / "PlotWindow.qml"
            quick = Path(__file__).resolve().parents[2] / "presentation" / "qt" / "quick"
            source.write_text(f'''import QtQuick
import QtQuick.Controls.Basic
import "{quick.as_uri()}" as Local
ApplicationWindow {{
    id: root
    required property var first
    required property var second
    required property var theme
    property bool showFirst: true
    Local.PlotFrame {{
        width: parent.width / 2; height: parent.height
        visible: root.showFirst; plot: root.first; adapter: root.first.adapter
        theme: root.theme
    }}
    Local.PlotFrame {{
        x: parent.width / 2; width: parent.width / 2; height: parent.height
        plot: root.second; adapter: root.second.adapter; theme: root.theme
    }}
}}
''', encoding="utf-8")
            engine, window = load_application_window(
                {"first": first, "second": second, "theme": quick_theme()},
                source=source, plots=(first, second),
            )
        try:
            window.show()
            first.update_plot({"series": {"cable1": ([2.4, 3.5], [1, 2])}})
            second.update_plot({"series": {"cable1": ([2.4, 3.5], [7, 8])}})
            self.assertTrue(wait_for_quick(lambda: first.adapter.source and second.adapter.source))
            self.assertNotEqual(first.adapter.source, second.adapter.source)
            self.assertNotEqual(first._provider.requestImage("", QSize(), QSize()),
                                second._provider.requestImage("", QSize(), QSize()))
            old = first.adapter.source
            window.setProperty("showFirst", False)
            first.update_plot({"series": {"cable1": ([2.4, 3.5], [3, 4])}})
            self.assertFalse(first._timer.isActive())
            first.flush_pending()
            self.assertEqual(first.adapter.source, old)
            window.setProperty("showFirst", True)
            self.assertTrue(wait_for_quick(lambda: first.adapter.source != old))
            self.assertEqual(list(first.ax1.lines[0].get_ydata()), [3, 4])
            limits = first.ax1.get_xlim()
            first.adapter.zoom(1)
            first.flush_pending()
            self.assertNotEqual(first.ax1.get_xlim(), limits)
            first.adapter.zoom(0)
            first.flush_pending()
            self.assertEqual(first.ax1.get_xlim(), limits)
        finally:
            window.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_failed_frame_keeps_last_good_image_and_retries_on_request(self):
        chart = self._chart()
        before = chart._adapter.source
        chart.update_plot({"series": {"cable1": ([2.4, 3.5], [3.0, 4.0])}})
        with patch("presentation.qt.quick.plot.agg_image", side_effect=RuntimeError("copy failed")):
            with self.assertLogs("presentation.qt.quick.plot", level="ERROR"):
                chart.flush_pending()
        self.assertEqual(chart._adapter.source, before)
        self.assertFalse(chart._timer.isActive())
        chart.flush_pending()
        self.assertNotEqual(chart._adapter.source, before)
        self.assertEqual(list(chart.ax1.lines[0].get_ydata()), [3.0, 4.0])

    def test_target_label_outside_narrow_gain_limits_does_not_block_frames(self):
        chart = QuickPlot("narrow-gain")
        chart.setViewport(True, 1023, 625, 1.0)
        chart.set_target_bands([PlotTargetBand(1, 29.9, 30.1, "5dB 压缩目标")])
        chart.update_plot({"sweep_data": {"gain": [35.0, 35.0 + 1e-10]}})
        chart.flush_pending()
        self.assertTrue(chart.adapter.has_data)
        self.assertEqual(chart._overlay_regions, [])

        revision = chart.adapter.revision
        chart.update_plot({"sweep_data": {"gain": [35.0, 30.0]}})
        chart.flush_pending()
        self.assertGreater(chart.adapter.revision, revision)
        self.assertEqual(len(chart._overlay_regions), 1)

    def test_frequency_traces_can_be_read_and_zoomed_while_measurement_updates(self):
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        chart = QuickPlot("traces", host, panels=("input_output", "gain"), draw_interval_ms=0)
        chart.register_provider(host.engine())
        host.load_component("PlotFrame.qml", {
            "plot": chart, "adapter": chart.adapter, "zoomControls": False,
            "traceInteraction": True, "frequencyNavigation": True,
        })
        host.resize(840, 500)
        host.show()
        chart.adapter.set_frequency_navigation([2.4, 3.5], 1, False)
        self.app.processEvents()
        # QQuickWidget's offscreen window is hidden, unlike the production window.
        chart.setViewport(True, host.width(), host.rootObject().property("plotHeight"), 1.0)

        def update(selected, inputs, outputs):
            chart.update_plot({"frequency": selected, "frequency_records": [
                {"frequency": 2.4, "sweep_data": {
                    "input_power_dut": [-20, -10], "output_power_dut": [10, 20], "gain": [30, 30],
                }},
                {"frequency": 3.5, "sweep_data": {
                    "input_power_dut": inputs, "output_power_dut": outputs, "gain": [25] * len(inputs),
                }},
            ]})
            chart.flush_pending()

        update(3.5, [-20, -10], [5, 15])
        self.assertTrue(wait_for_quick(lambda: chart.adapter.has_data))
        panel, gain_panel = chart._panels
        self.assertEqual([panel.selected_frequency, gain_panel.selected_frequency], [3.5, 3.5])
        self.assertEqual(list(panel.reference_lines), [2.4])

        frame = quick_control(host, "plotFrame")
        pointer = quick_control(host, "plotPointer")
        px, py = panel.axis.transData.transform((-20, 10))
        width, height = frame.property("paintedWidth"), frame.property("paintedHeight")
        pos = frame.mapToScene(QPointF(
            (frame.width() - width) / 2 + px / chart._provider.frame.width() * width,
            (frame.height() - height) / 2 + (1 - py / chart._provider.frame.height()) * height,
        ))
        global_pos = QPointF(host.mapToGlobal(pos.toPoint()))
        move = QMouseEvent(QEvent.Type.MouseMove, pos, global_pos, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
        self.app.sendEvent(host, move)
        self.assertIn("2.4 GHz", pointer.property("pointText"))
        self.assertIn("输入功率 (dBm)  -20.000", pointer.property("pointText"))

        original_limits = panel.axis.get_xlim()
        gain_limits = gain_panel.axis.get_xlim()
        wheel = QWheelEvent(pos, global_pos, QPoint(), QPoint(0, 120), Qt.NoButton,
                            Qt.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        self.app.sendEvent(host, wheel)
        chart.flush_pending()
        zoomed_limits = panel.axis.get_xlim()
        self.assertNotEqual(zoomed_limits, original_limits)
        self.assertEqual(gain_panel.axis.get_xlim(), gain_limits)
        self.assertAlmostEqual(panel.axis.transData.transform((-20, 10))[0], px)

        chart.adapter.set_frequency_navigation([2.4, 3.5], 0, True)
        update(2.4, [-20, -10, 2], [5, 15, 27])
        self.assertEqual(panel.selected_frequency, 2.4)
        self.assertEqual(list(panel.reference_lines[3.5].get_ydata()), [5, 15, 27])
        self.assertEqual(panel.axis.get_xlim(), zoomed_limits)
        # 频点行出现后绘图区才会下移；等工具栏落到绘图区之上再点复位，
        # 否则按下会落到绘图区的悬停/点击层上。
        reset = quick_control(host, "plotResetWheelZoom")
        self.assertTrue(wait_for_quick(
            lambda: reset.mapToScene(QPointF(0, reset.height())).y()
            <= frame.mapToScene(QPointF(0, 0)).y()))
        click_quick_control(host, "plotResetWheelZoom")
        chart.flush_pending()
        self.assertGreater(panel.axis.get_xlim()[1], 2)
        chart.clear_plots()
        # 离屏测试宿主没有真实可见窗口，QML 会把视口标记回不可见；显式恢复后再刷新。
        chart.setViewport(True, host.width(), host.rootObject().property("plotHeight"), 1.0)
        chart.flush_pending()
        self.assertEqual(panel.reference_lines, {})
        self.assertFalse(chart.adapter.has_data)

    def test_clicking_a_trace_highlights_it_and_cycles_on_overlap(self):
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        chart = QuickPlot("pick", host, panels=("input_output",), draw_interval_ms=0)
        chart.register_provider(host.engine())
        host.load_component("PlotFrame.qml", {
            "plot": chart, "adapter": chart.adapter, "zoomControls": False,
            "traceInteraction": True, "frequencyNavigation": True,
        })
        host.resize(840, 520)
        host.show()
        chart.adapter.set_frequency_navigation([2.4, 3.5], 1, False)
        self.app.processEvents()
        chart.setViewport(True, host.width(), host.rootObject().property("plotHeight"), 1.0)
        chart.update_plot({"frequency": 2.4, "frequency_records": [
            {"frequency": 2.4, "sweep_data": {
                "input_power_dut": [-20, -10], "output_power_dut": [10, 20]}},
            {"frequency": 3.5, "sweep_data": {
                "input_power_dut": [-30, -10], "output_power_dut": [5, 20]}},
        ]})
        chart.flush_pending()
        self.assertTrue(wait_for_quick(lambda: chart.adapter.has_data))
        panel = chart._panels[0]
        self.assertEqual(panel.selected_frequency, 2.4)
        self.assertEqual(list(panel.reference_lines), [3.5])

        pointer = quick_control(host, "plotPointer")
        picked = []
        chart.adapter.frequency_selected.connect(picked.append)

        # 灰色迹线的独有采样点：悬停给出可点击提示，单击把高亮切到 3.5。
        scene = _plot_scene_position(host, chart, panel, (-30, 5))
        global_pos = QPointF(host.mapToGlobal(scene.toPoint()))
        self.app.sendEvent(host, QMouseEvent(
            QEvent.Type.MouseMove, scene, global_pos, Qt.NoButton, Qt.NoButton, Qt.NoModifier))
        self.assertTrue(pointer.property("hoverTrace"))
        self.assertEqual(pointer.property("cursorShape"), Qt.CursorShape.PointingHandCursor)
        QTest.mouseClick(host, Qt.MouseButton.LeftButton, pos=scene.toPoint())
        self.assertEqual(picked, [3.5])

        # 交叉点：两条迹线都在 (-10, 20)，原地重复点击依次切换到另一条。
        x, y = _plot_image_coords(chart, panel, (-10, 20))
        frame = chart._provider.frame
        radius = (10 / frame.width(), 10 / frame.height())
        self.assertEqual({chart._pick_at(x, y, *radius), chart._pick_at(x, y, *radius)}, {2.4, 3.5})

        # 空白处不改变高亮：绘图侧返回 -1，QML 侧据此不发选择信号。
        self.assertEqual(chart._pick_at(0.02, 0.02, *radius), -1.0)
        self.assertEqual(picked, [3.5])

    def test_plot_without_zoom_controls_keeps_fitted_frame_and_refreshes_data(self):
        chart = _TestPlotHost(panels=CABLE_LOSS_PANELS, zoom_controls=False)
        self.addCleanup(destroy_widgets, chart)
        chart.resize(820, 540)
        chart.show()
        chart.update_plot({"series": {"cable1": ([2.4, 3.5], [1.0, 2.0])}})
        chart.flush_pending()
        root = chart.rootObject()
        for name in ("plotZoomOut", "plotZoomIn", "plotZoomReset"):
            self.assertIsNone(root.findChild(QQuickItem, name))
        frame = quick_control(chart, "plotFrame")
        old_source = frame.property("source")
        self.assertTrue(old_source)
        self.assertGreater(frame.property("sourceSize").width(), 0)
        self.assertFalse(chart.grabFramebuffer().isNull())
        chart.update_plot({"series": {"cable1": ([2.4, 3.5], [3.0, 4.0])}})
        chart.flush_pending()
        self.assertNotEqual(frame.property("source"), old_source)
        self.assertEqual(list(chart.ax1.lines[0].get_ydata()), [3.0, 4.0])

    def test_empty_plot_resets_zoom_before_next_frequency(self):
        chart = self._chart()
        limits = chart.ax1.get_xlim()
        click_quick_control(chart, "plotZoomIn")
        chart.flush_pending()
        self.assertNotEqual(chart.ax1.get_xlim(), limits)
        chart.update_plot({"series": {}})
        chart.flush_pending()
        self.assertFalse(quick_control(chart, "plotZoomReset").isEnabled())
        chart.update_plot({"series": {"cable1": ([2.4, 3.5], [1.0, 2.0])}})
        chart.flush_pending()
        self.assertEqual(chart.ax1.get_xlim(), limits)

    def test_device_pixel_ratio_change_republishes_without_new_data_or_size(self):
        chart = self._chart()
        visible_source = chart._adapter.source
        with patch.object(chart, "devicePixelRatioF", return_value=2.0):
            self.app.sendEvent(chart, QEvent(QEvent.Type.DevicePixelRatioChange))
            self.assertTrue(wait_for_quick(lambda: chart._adapter.source != visible_source))
            self.assertEqual(chart.figure.dpi, 200)
        chart.hide()
        with patch.object(chart, "devicePixelRatioF", return_value=2.5):
            self.app.sendEvent(chart, QEvent(QEvent.Type.DevicePixelRatioChange))
            self.assertFalse(chart._timer.isActive())
            chart.show()
            self.assertTrue(wait_for_quick(lambda: chart.figure.dpi == 250))

    def test_snapshot_is_coalesced_while_hidden_and_published_on_show(self):
        chart = _TestPlotHost(panels=CABLE_LOSS_PANELS)
        self.addCleanup(destroy_widgets, chart)
        chart.resize(820, 540)
        chart.show()
        chart.flush_pending()
        frame = quick_control(chart, "plotFrame")
        old_source = frame.property("source")
        self.assertFalse(quick_control(chart, "plotZoomIn").isEnabled())
        chart.hide()

        calls = []
        chart.update_plot_snapshot(lambda: calls.append("superseded"))
        chart.update_plot_snapshot(lambda: calls.append("current") or {
            "series": {"cable1": ([2.4, 3.5], [1.0, 2.0])},
        })
        QTest.qWait(120)
        self.assertEqual(calls, [])
        self.assertEqual(frame.property("source"), old_source)

        chart.show()
        self.assertTrue(wait_for_quick(lambda: calls == ["current"]))
        self.assertNotEqual(frame.property("source"), old_source)
        self.assertGreater(frame.property("sourceSize").width(), 0)
        self.assertFalse(chart.grabFramebuffer().isNull())
        limits = chart.ax1.get_xlim()
        self.assertEqual(chart.ax1.get_xlabel(), "频率 (GHz)")
        self.assertEqual(chart.ax1.get_ylabel(), "线缆1 线损 (dB)")
        click_quick_control(chart, "plotZoomIn")
        chart.flush_pending()
        self.assertGreater(chart.ax1.get_xlim()[0], limits[0])
        self.assertLess(chart.ax1.get_xlim()[1], limits[1])
        click_quick_control(chart, "plotZoomReset")
        chart.flush_pending()
        self.assertEqual(chart.ax1.get_xlim(), limits)
        current_source = frame.property("source")
        chart.hide()
        chart.show()
        self.assertFalse(chart._timer.isActive())
        chart.flush_pending()
        self.assertEqual(frame.property("source"), current_source)

    def test_mount_owns_image_provider_and_throttle_timer(self):
        chart = _TestPlotHost(panels=CABLE_LOSS_PANELS)
        self.addCleanup(destroy_widgets, chart)
        chart.resize(820, 540)
        chart.show()
        self.assertIs(chart.engine().imageProvider("plot"), chart._provider)
        self.assertIs(chart._timer.parent(), chart)
        self.assertTrue(chart._timer.isSingleShot())
        self.assertEqual(chart._timer.interval(), 100)
        chart.hide()
        self.assertFalse(chart._timer.isActive())


if __name__ == "__main__":
    unittest.main()
