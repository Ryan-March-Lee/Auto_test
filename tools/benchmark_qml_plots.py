"""Compare Widgets and QML using the same historical measurement result."""

import argparse
import json
import os
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter
from unittest.mock import patch

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStackedWidget, QWidget

from application.dto import CableLossMeasurementResult, MeasurementStatus
from application.dto.measurement_results import measurement_result_from_document
from application.ports.gui_data_service import LoadedResultDto
from presentation.qt.history_view_model import HistoryViewModel
from presentation.qt.quick.plot_widget import QuickPlotWidget
from presentation.qt.plot_figure import (
    ALL_PANELS,
    CABLE_LOSS_PANELS,
    DRIVER_MAPPING_PANELS,
)
from presentation.qt.realtime_plot import RealTimePlotWidget
from presentation.qt.visualization_page import VisualizationPage


class _WidgetsProbe(RealTimePlotWidget):
    def __init__(self, parent=None, panels=None, *, draw_interval_ms=None):
        # Replace the chart host only, keeping the Widgets scheduling policy.
        self.revision = 0
        super().__init__(panels=panels)
        if draw_interval_ms is not None:
            self._draw_timer.setInterval(draw_interval_ms)
        self.setParent(parent)

    def _blit(self):
        super()._blit()
        self.revision += 1


def _revision(widget):
    return widget._adapter.revision if isinstance(widget, QuickPlotWidget) else widget.revision


def _wait(app, predicate):
    deadline = perf_counter() + 5
    while not predicate():
        if perf_counter() >= deadline:
            raise RuntimeError("Expected plot frame was not published")
        QTest.qWait(1)
    app.processEvents()


def _sample_report(samples):
    return {
        "p50_ms": round(median(samples), 2),
        "p95_ms": round(quantiles(samples, n=20, method="inclusive")[18], 2),
        "samples_ms": [round(sample, 2) for sample in samples],
    }


def _measure(app, widget, record, repetitions):
    stack = QStackedWidget()
    stack.addWidget(widget)
    other_page = QWidget()
    stack.addWidget(other_page)
    stack.resize(900, 600)
    stack.show()
    QTest.qWait(250)
    quick = isinstance(widget, QuickPlotWidget)

    def draw(data, *, rebuild=False):
        previous = _revision(widget)
        if rebuild:
            widget.invalidate_background()
        if not quick:
            # This benchmark measures rendering itself; omit the 100 ms throttle in both hosts.
            widget._draw_ready = True
        start = perf_counter()
        widget.update_plot(data)
        if quick:
            widget.flush_pending()
        app.processEvents()
        elapsed = (perf_counter() - start) * 1000
        if _revision(widget) == previous:
            raise RuntimeError("Render benchmark did not publish a frame")
        return elapsed

    draw(record, rebuild=True)
    point_count = sum(len(axis.lines[0].get_xdata()) for axis in widget.figure.axes if axis.lines)
    # Change dynamic artists without expanding the axes.
    alternate = dict(record)
    if "series" in alternate:
        alternate["marker_frequency"] = next(
            (x for xs, _ys in record["series"].values() for x in xs if x != record["marker_frequency"]),
            None,
        )
    else:
        alternate["sweep_data"] = {
            name: values[:1] + values[1:-1][::-1] + values[-1:] if len(values) > 2 else values
            for name, values in record["sweep_data"].items()
        }
    samples = [draw(alternate if i % 2 == 0 else record) for i in range(repetitions)]
    rebuilt = [draw(record, rebuild=True) for _ in range(5)]
    summary = {
        "points": point_count,
        "cached": _sample_report(samples),
        "rebuild": _sample_report(rebuilt),
    }
    if quick:
        summary["frame_pixels"] = widget._provider.frame.size().toTuple()
        summary["graphics_api"] = widget.quickWindow().rendererInterface().graphicsApi().name
    else:
        summary["frame_pixels"] = widget.canvas.get_width_height(physical=True)
    stack.close()
    return summary


def _measure_history(app, dto, plot_class):
    history = HistoryViewModel()
    with patch("presentation.qt.visualization_page.QuickPlotWidget", plot_class):
        page = VisualizationPage(history=history, chooser=lambda: dto)
    stack = QStackedWidget()
    stack.addWidget(page)
    other = QWidget()
    stack.addWidget(other)
    stack.resize(1280, 760)
    stack.show()
    widget = page.data_plot_widget
    revision = _revision(widget)
    if not page.load_test_data():
        raise RuntimeError("History page did not load benchmark result")
    _wait(app, lambda: _revision(widget) > revision)
    frequency = []
    cached_return = []
    updated_return = []

    def change_frequency():
        if history.has_next:
            page.freq_next_btn.click()
        else:
            page.freq_prev_btn.click()

    def verify(index):
        view = history.loaded
        if history.frequency_index != index:
            raise RuntimeError("History action did not select the expected frequency")
        if isinstance(dto.result, CableLossMeasurementResult):
            for axis in widget.figure.axes:
                xs = list(axis.lines[0].get_xdata())
                marker = axis.lines[1]
                if view.frequencies[index] in xs and (
                    not marker.get_visible() or list(marker.get_xdata()) != [view.frequencies[index]]
                ):
                    raise RuntimeError("Published frame has the wrong cable-loss marker")
        if widget.target_bands() != page._target_bands_for_current_frequency():
            raise RuntimeError("Published frame has the wrong compression bands")
        if not isinstance(dto.result, CableLossMeasurementResult):
            series, _has_output = widget._sweep_series(view.plot_record(index)["sweep_data"])
            for key, axis in zip(widget.panel_keys(), widget.figure.axes):
                expected = series[key]
                line = axis.lines[0]
                if line.get_visible() != (expected is not None) or (
                    expected is not None and (list(line.get_xdata()), list(line.get_ydata())) != expected
                ):
                    raise RuntimeError(f"Published frame has the wrong sweep data for {key}")

    for _ in range(10):
        if history.frequency_count > 1:
            index = history.frequency_index + (1 if history.has_next else -1)
            revision = _revision(widget)
            start = perf_counter()
            change_frequency()
            _wait(app, lambda: _revision(widget) > revision)
            frequency.append((perf_counter() - start) * 1000)
            verify(index)
        stack.setCurrentWidget(other)
        app.processEvents()
        start = perf_counter()
        stack.setCurrentWidget(page)
        app.processEvents()
        cached_return.append((perf_counter() - start) * 1000)
        if history.frequency_count > 1:
            stack.setCurrentWidget(other)
            app.processEvents()
            index = history.frequency_index + (1 if history.has_next else -1)
            revision = _revision(widget)
            change_frequency()
            start = perf_counter()
            stack.setCurrentWidget(page)
            _wait(app, lambda: _revision(widget) > revision)
            updated_return.append((perf_counter() - start) * 1000)
            verify(index)
    stack.close()
    report = {"return_cached_gui_dispatch": _sample_report(cached_return)}
    if frequency:
        report["frequency_to_frame"] = _sample_report(frequency)
        report["return_to_updated_frame"] = _sample_report(updated_return)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path, nargs="?", default=Path("test_results/cable_loss_results.json"))
    args = parser.parse_args()
    document = json.loads(args.result.read_text(encoding="utf-8-sig"))
    if "measurement_type" in document or "canonical_model" in document:
        result = measurement_result_from_document(document)
    else:
        result = CableLossMeasurementResult.from_service_payload(
            document, run_id="chart-benchmark", status=MeasurementStatus.COMPLETED,
        )
    history = HistoryViewModel()
    dto = LoadedResultDto("benchmark", args.result.name, result)
    loaded = history.show(dto)
    if isinstance(result, CableLossMeasurementResult):
        panels = CABLE_LOSS_PANELS
    else:
        panels = ALL_PANELS if result.is_amplifier else DRIVER_MAPPING_PANELS
    record = loaded.plot_record(0)
    app = QApplication([])
    report = {
        "platform": app.platformName(), "device_pixel_ratio": app.devicePixelRatio(),
        "result": args.result.name, "frequency_count": len(loaded.frequencies),
        "qt_quick_backend": os.getenv("QT_QUICK_BACKEND", "default"),
        "render_only": {},
    }
    for selection in (panels[:1], panels):
        report["render_only"][str(len(selection))] = {
            "widgets": _measure(app, _WidgetsProbe(panels=selection), record, 30),
            "qml": _measure(app, QuickPlotWidget(panels=selection), record, 30),
        }
    report["history_actions"] = {
        "widgets": _measure_history(app, dto, _WidgetsProbe),
        "qml": _measure_history(app, dto, QuickPlotWidget),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
