"""共享绘图内核的直接用例：面板规格、数值辅助、视窗、目标带与固定数据绘制。

这些用例只使用 Matplotlib 的 Agg 画布，不需要 Qt 控件或 QApplication；它们覆盖
``presentation/qt/plot_figure.py`` 的纯函数入口与关键几何/帧计算，页面 UI 用例与
视觉签收不能替代这里的直接断言。
"""

from __future__ import annotations

import hashlib
import io
import subprocess
import sys
import unittest
from pathlib import Path

from matplotlib.backends.backend_agg import FigureCanvasAgg

from presentation.qt import plot_figure
from presentation.qt.plot_figure import (
    ALL_PANELS,
    CABLE_LOSS_PANELS,
    DRIVER_MAPPING_PANELS,
    PlotFigure,
    PlotTargetBand,
    compression_target_bands,
)

ROOT = Path(__file__).resolve().parents[2]
SIZE = (640, 480)
SWEEP = {
    "input_power_dut": [1.0, 2.0, 3.0, 4.0, 5.0],
    "output_power_dut": [24.5, 27.0, 29.5, 30.1, 30.4],
    "gain": [23.5, 25.0, 26.5, 26.1, 25.4],
    "efficiency": [12.5, 14.0, 15.5, 15.1, 14.4],
    "dc_power": [18.2, 19.4, 20.6, 21.1, 21.8],
}


class Harness(PlotFigure):
    """以 Agg 画布实现宿主钩子；内核本身不创建画布也不拥有控件。"""

    def __init__(self, panels=None):
        self._size = SIZE
        self.canvases = 0
        self.draws = 0
        self._init_plot(panels)

    def _create_canvas(self, figure):
        self.canvases += 1
        return FigureCanvasAgg(figure)

    def _mount_canvas(self, canvas):
        pass

    def _discard_canvas(self):
        pass

    def _frame_size(self):
        return self._size

    def invalidate_background(self):
        self._static_dirty = True

    def _request_draw(self):
        self.draws += 1


def _png_hash(plot) -> str:
    buffer = io.BytesIO()
    plot.figure.savefig(buffer, format="png", dpi=plot.figure.dpi)
    return hashlib.sha256(buffer.getvalue()).hexdigest()


def _update(plot, payload):
    plot.update_plot(payload)


class KernelImportTests(unittest.TestCase):
    def test_kernel_import_closure_has_no_qt_agg_widgets_or_host(self):
        script = (
            "import importlib, sys\n"
            "importlib.import_module('presentation.qt.plot_figure')\n"
            "print('QtWidgets' in sys.modules)\n"
            "print('matplotlib.backends.backend_qt5agg' in sys.modules)\n"
            "print('presentation.qt.realtime_plot' in sys.modules)\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.split(), ["False", "False", "False"])

    def test_kernel_does_not_own_a_canvas_or_controls(self):
        self.assertFalse(hasattr(PlotFigure, "_create_canvas"))
        self.assertFalse(hasattr(PlotFigure, "_mount_canvas"))
        self.assertEqual(PlotFigure.__mro__[1], object)


class PanelSpecTests(unittest.TestCase):
    def test_panel_collections_are_stable(self):
        self.assertEqual(ALL_PANELS, ("input_output", "gain", "efficiency", "dc_power"))
        self.assertEqual(DRIVER_MAPPING_PANELS, ("input_output", "gain"))
        self.assertEqual(CABLE_LOSS_PANELS, ("cable1", "cable2", "cable3", "cable4"))
        self.assertEqual(plot_figure._PANEL_SPECS["cable3"].digits, 3)
        self.assertEqual(plot_figure._PANEL_SPECS["dc_power"].digits, 2)

    def test_panel_selection_is_validated(self):
        self.assertEqual(plot_figure._panel_keys(None), ALL_PANELS)
        with self.assertRaises(TypeError):
            plot_figure._panel_keys("input_output")
        with self.assertRaises(ValueError):
            plot_figure._panel_keys(())
        with self.assertRaises(ValueError):
            plot_figure._panel_keys(("nope",))
        with self.assertRaises(TypeError):
            plot_figure._panel_keys((1,))
        with self.assertRaises(ValueError):
            plot_figure._panel_keys(("gain", "gain"))

    def test_panels_can_be_narrowed_and_rebuilt(self):
        plot = Harness()
        self.assertEqual(plot.panel_keys(), ALL_PANELS)
        self.assertEqual(plot.canvases, 1)
        plot.set_panels(DRIVER_MAPPING_PANELS)
        self.assertEqual(plot.panel_keys(), DRIVER_MAPPING_PANELS)
        self.assertEqual(plot.canvases, 2)
        self.assertTrue(hasattr(plot, "ax1") and hasattr(plot, "ax2"))
        self.assertFalse(hasattr(plot, "ax3"))
        self.assertEqual(plot.set_panels(DRIVER_MAPPING_PANELS), None)
        self.assertEqual(plot.canvases, 2)


class TargetBandTests(unittest.TestCase):
    def test_target_band_validates_fields(self):
        with self.assertRaises(TypeError):
            PlotTargetBand("0", 1.0, 2.0)
        with self.assertRaises(ValueError):
            PlotTargetBand(4, 1.0, 2.0)
        with self.assertRaises(TypeError):
            PlotTargetBand(0, "low", 2.0)
        with self.assertRaises(ValueError):
            PlotTargetBand(0, float("nan"), 2.0)
        with self.assertRaises(ValueError):
            PlotTargetBand(0, 2.0, 1.0)
        with self.assertRaises(TypeError):
            PlotTargetBand(0, 1.0, 2.0, 3)

    def test_compression_target_bands_follow_compression_type(self):
        bands = compression_target_bands(26.5, "3dB")
        self.assertEqual(len(bands), 1)
        band = bands[0]
        self.assertEqual(band.panel, 1)
        self.assertAlmostEqual(band.low, 23.4)
        self.assertAlmostEqual(band.high, 23.6)
        self.assertEqual(band.label, "3dB 压缩目标")
        self.assertEqual(compression_target_bands(None, "3dB"), ())
        self.assertEqual(compression_target_bands(26.5, "unknown"), ())
        self.assertEqual(compression_target_bands("bad", "1dB"), ())
        self.assertEqual(compression_target_bands(float("nan"), "5dB"), ())

    def test_bands_are_artists_with_one_label(self):
        plot = Harness(("input_output", "gain"))
        _update(plot, {"sweep_data": SWEEP, "marker_frequency": 3.0})
        plot.set_target_bands((PlotTargetBand(1, 24.6, 25.4, "压缩目标"),))
        self.assertEqual(plot.target_bands(), (PlotTargetBand(1, 24.6, 25.4, "压缩目标"),))
        self.assertEqual(len(plot._panels[1].bands), 2)
        self.assertEqual(len(plot._panels[0].bands), 0)
        plot.set_target_bands(())
        self.assertEqual(plot.target_bands(), ())
        self.assertEqual(plot._panels[1].bands, [])
        with self.assertRaises(TypeError):
            plot.set_target_bands("band")
        with self.assertRaises(TypeError):
            plot.set_target_bands((1, 2))


class NumericHelperTests(unittest.TestCase):
    def test_numeric_lists_require_finite_values(self):
        self.assertEqual(plot_figure._numeric_list([1, "2.5"]), [1.0, 2.5])
        self.assertIsNone(plot_figure._numeric_list([]))
        self.assertIsNone(plot_figure._numeric_list("12"))
        self.assertIsNone(plot_figure._numeric_list([1.0, float("inf")]))
        self.assertIsNone(plot_figure._numeric_list([1.0, object()]))

    def test_pairs_truncate_and_indices_fill_x(self):
        self.assertEqual(plot_figure._pair([1, 2, 3], [4, 5]), ([1, 2], [4, 5]))
        self.assertIsNone(plot_figure._pair(None, [4, 5]))
        self.assertIsNone(plot_figure._pair([], [4, 5]))
        self.assertEqual(plot_figure._indices([7.0, 8.0]), [0.0, 1.0])
        self.assertIsNone(plot_figure._indices(None))

    def test_padded_bounds_use_one_step_and_grow_only(self):
        self.assertEqual(plot_figure._padded_bounds([float(i) for i in range(11)]), (-1.0, 11.0))
        self.assertEqual(plot_figure._padded_bounds([5.0, 5.0]), (4.75, 5.25))
        self.assertEqual(
            plot_figure._padded_bounds([2.0, 3.0], current=(0.0, 100.0)),
            (0.0, 100.0),
        )
        self.assertEqual(plot_figure._padded_bounds([1.0]), (0.95, 1.05))


class PlotFigureBehaviourTests(unittest.TestCase):
    def test_sweep_populates_all_four_panels(self):
        plot = Harness()
        _update(plot, {"sweep_data": SWEEP, "marker_frequency": 3.0})
        self.assertEqual([panel.has_data for panel in plot._panels], [True] * 4)
        gain = plot._panels[1]
        self.assertTrue(plot._output_axis)
        self.assertEqual(gain.axis.get_xlabel(), "输出功率 (dBm)")
        self.assertLessEqual(gain.xlim[0], 24.5)
        self.assertGreaterEqual(gain.xlim[1], 30.4)
        for panel in plot._panels:
            self.assertIsNone(panel.hint)
            self.assertIsNotNone(panel.annotation)
        # 只有横轴包含 3.0 的面板（输入功率与测量点）出现最新点标注。
        self.assertEqual(
            [panel.annotation.get_visible() for panel in plot._panels],
            [True, False, False, True],
        )
        self.assertGreater(plot.draws, 0)
        self.assertTrue(plot._static_dirty)

    def test_missing_output_power_uses_measurement_points(self):
        payload = {
            "sweep_data": {
                "input_power_sg": [1.0, 2.0, 3.0],
                "gain": [10.0, 11.0, 12.0],
                "efficiency": [5.0, 6.0, 7.0],
                "dc_power": [1.0, 1.5, 2.0],
            },
            "marker_frequency": 2.0,
        }
        plot = Harness(DRIVER_MAPPING_PANELS)
        _update(plot, payload)
        gain = plot._panels[1]
        self.assertFalse(plot._output_axis)
        self.assertEqual(gain.axis.get_xlabel(), "测量点")
        self.assertLessEqual(gain.xlim[0], 0.0)
        self.assertGreaterEqual(gain.xlim[1], 2.0)
        self.assertEqual(list(gain.line.get_xdata()), [0.0, 1.0, 2.0])
        self.assertEqual(list(gain.line.get_ydata()), [10.0, 11.0, 12.0])
        self.assertFalse(plot._panels[0].has_data)

    def test_invalid_payload_keeps_previous_frame_and_logs(self):
        plot = Harness(("input_output", "gain"))
        _update(plot, {"sweep_data": SWEEP})
        self.assertTrue(plot._panels[0].has_data)
        # series 分支把非法项当作“无数据”，不向测量线程抛出。
        _update(plot, {"series": {"input_output": 3, "gain": ([1.0], [2.0])}})
        self.assertFalse(plot._panels[0].has_data)
        self.assertTrue(plot._panels[1].has_data)
        self.assertIsNotNone(plot._panels[0].hint)

    def test_clear_plots_returns_to_waiting_state(self):
        plot = Harness()
        _update(plot, {"sweep_data": SWEEP, "marker_frequency": 3.0})
        plot.set_target_bands((PlotTargetBand(1, 24.6, 25.4),))
        plot.clear_plots()
        self.assertEqual(plot.target_bands(), ())
        self.assertEqual(plot._panels[0].bands, [])
        self.assertEqual([panel.has_data for panel in plot._panels], [False] * 4)
        for panel in plot._panels:
            self.assertIsNotNone(panel.hint)
            self.assertIsNone(panel.annotation)
            self.assertEqual(panel.xlim, (0.0, 1.0))
            self.assertEqual(panel.ylim, (0.0, 1.0))
        self.assertTrue(plot._output_axis)

    def test_rendering_is_deterministic_and_data_dependent(self):
        plot = Harness()
        _update(plot, {"sweep_data": SWEEP, "marker_frequency": 3.0})
        first = _png_hash(plot)
        self.assertEqual(_png_hash(plot), first)
        _update(plot, {"sweep_data": {**SWEEP, "dc_power": [1.0, 2.0, 3.0, 4.0, 5.0]}})
        self.assertNotEqual(_png_hash(plot), first)
        plot.clear_plots()
        self.assertNotEqual(_png_hash(plot), first)

    def test_marker_annotation_tracks_selected_point(self):
        plot = Harness()
        _update(plot, {"sweep_data": SWEEP, "marker_frequency": 27.0})
        gain = plot._panels[1]
        self.assertTrue(gain.marker.get_visible())
        self.assertEqual(
            (list(gain.marker.get_xdata()), list(gain.marker.get_ydata())),
            ([27.0], [25.0]),
        )
        self.assertEqual(gain.annotation.xy, (27.0, 25.0))
        self.assertEqual(gain.annotation.get_text(), "25.0")
        alignment = (gain.annotation.get_ha(), gain.annotation.get_va())
        self.assertIn(alignment, plot_figure._ANNOTATION_SIDES)
        _update(plot, {"sweep_data": SWEEP, "marker_frequency": 999.0})
        self.assertFalse(gain.marker.get_visible())
        self.assertFalse(gain.annotation.get_visible())

    def test_cable_series_use_their_own_digits_and_axes(self):
        plot = Harness(CABLE_LOSS_PANELS)
        payload = {
            "series": {
                "cable2": ([2.4, 3.5], [0.5, 1.25]),
            },
            "marker_frequency": 3.5,
        }
        _update(plot, payload)
        panel = plot._panels[1]
        self.assertTrue(panel.has_data)
        self.assertEqual(panel.axis.get_ylabel(), "线缆2 线损 (dB)")
        self.assertEqual(panel.annotation.get_text(), "1.250")
        self.assertEqual(plot._panels[0].line.get_visible(), False)


if __name__ == "__main__":
    unittest.main()
