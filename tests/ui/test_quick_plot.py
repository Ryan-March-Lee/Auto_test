"""Shared Agg-to-QML plot surface behavior (test mount only; no production Widgets host)."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QSize
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.application_window import load_application_window
from presentation.qt.quick.plot import QuickPlot, _AggPlot
from presentation.qt.plot_figure import CABLE_LOSS_PANELS, PlotTargetBand
from presentation.qt.realtime_plot import RealTimePlotWidget
from tests.support.qml_test_host import QmlTestHost
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import wait_for_quick

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class _TestPlotHost(QmlTestHost, _AggPlot):
    """Test-only Qt Quick widget mount around the shared plot scheduling mixin."""

    def __init__(self, parent=None, panels=None, *, draw_interval_ms=_AggPlot.DRAW_INTERVAL_MS):
        super().__init__(parent)
        self.setObjectName("quickPlotPanel")
        self.setMinimumSize(480, 370)
        self._setup_frame("plot", draw_interval_ms)
        self.engine().addImageProvider("plot", self._provider)
        self.load_component("PlotFrame.qml", {
            "adapter": self._adapter, "frequencyNavigation": False,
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
    property bool showFirst: true
    Local.PlotFrame {{
        width: parent.width / 2; height: parent.height
        visible: root.showFirst; plot: root.first; adapter: root.first.adapter
        theme: ({{surface: "white"}})
    }}
    Local.PlotFrame {{
        x: parent.width / 2; width: parent.width / 2; height: parent.height
        plot: root.second; adapter: root.second.adapter; theme: ({{surface: "white"}})
    }}
}}
''', encoding="utf-8")
            engine, window = load_application_window(
                {"first": first, "second": second}, source=source, plots=(first, second),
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

    def test_qml_and_widgets_share_coordinates_and_reject_invalid_series(self):
        for panels, record in (
            (CABLE_LOSS_PANELS, {"series": {
                "cable1": ([2.4, 3.5], [1.0, 2.0]),
                "cable2": ([2.4], [float("nan")]),
            }}),
            (None, {"sweep_data": {
                "input_power_dut": [-20, -10], "output_power_dut": [4, 14],
                "gain": [24, 25], "efficiency": [5, 12], "dc_power": [0.5, 1.2],
            }}),
        ):
            quick = _TestPlotHost(panels=panels)
            legacy = RealTimePlotWidget(panels=panels)
            self.addCleanup(destroy_widgets, quick, legacy)
            quick.show()
            quick.update_plot(record)
            quick.flush_pending()
            legacy.update_plot(record)
            for actual, expected in zip(quick.figure.axes, legacy.figure.axes, strict=True):
                self.assertEqual(actual.get_xlim(), expected.get_xlim())
                self.assertEqual(actual.get_ylim(), expected.get_ylim())
                self.assertEqual(actual.get_xlabel(), expected.get_xlabel())
                self.assertEqual(actual.get_ylabel(), expected.get_ylabel())
                for line, baseline in zip(actual.lines, expected.lines, strict=True):
                    self.assertEqual(line.get_visible(), baseline.get_visible())
                    self.assertEqual(list(line.get_xdata()), list(baseline.get_xdata()))
                    self.assertEqual(list(line.get_ydata()), list(baseline.get_ydata()))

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
