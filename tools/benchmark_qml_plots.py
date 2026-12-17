"""Compare Widgets and QML plot rendering using the same historical measurement result.

H6 退役了 Widgets 历史结果页，原先基于旧页面控件的历史动作耗时对比随页面一起移除；
本工具保留同结果下的 Widgets/QML 绘图渲染对比。
"""

import argparse
import json
import os
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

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
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
