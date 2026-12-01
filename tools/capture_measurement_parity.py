"""Measurement-specific samplers for capture_qml_widget_baseline.py."""

from shutil import copy2
from time import monotonic
from unittest.mock import patch

from PySide6.QtCore import QPoint, QPointF, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QMessageBox

from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_state import (
    MeasurementKind, MeasurementResultReference, MeasurementStatus, MeasurementViewState,
)
from presentation.qt.stage_result_selection import (
    load_amplifier_cable_loss, load_amplifier_driver_mapping, load_cable_loss_result,
    load_driver_mapping_cable_loss,
)
from presentation.qt.theme import MOTION_DATA_MS, MOTION_REVEAL_MS
from tests.support.quick_controls import click_quick_control, quick_control


def _widget_rect(widget, window):
    origin = widget.mapTo(window, QPoint())
    return [origin.x(), origin.y(), widget.width(), widget.height()]


def _quick_rect(item, host=None, window=None):
    origin = item.mapToScene(QPointF())
    if host is not None:
        origin += QPointF(host.mapTo(window, QPoint()))
    return [round(value, 2) for value in (origin.x(), origin.y(), item.width(), item.height())]


def _quick_descendant(parent, name):
    pending = parent.childItems()
    while pending:
        item = pending.pop()
        if item.objectName() == name:
            return item
        pending.extend(item.childItems())
    raise RuntimeError(f"Missing {name} in {parent.objectName()}")


def _geometry(frontend, window, stage):
    header = "cableLossMonitor" if stage == "cable_loss" else "measurementReadout"
    actions = ("startCableLoss", "stopCableLoss", "loadCableLoss", "viewCableDiagram")
    stages = ["cable_loss", "amplifier", "visualization"]
    stage_host = window if frontend == "qml" else window.measurement_workspace.rail
    try:
        driver_stage = quick_control(stage_host, "stage_driver_mapping")
    except AssertionError:
        pass
    else:
        if driver_stage.isVisible():
            stages.insert(1, "driver_mapping")
    zoom = ("plotZoomOut", "plotZoomIn", "plotZoomReset")
    if frontend == "qml":
        names = {
            "page": "measurementStagePage", "left": "measurementLeftPanel",
            "console": "measurementRunConsole", "controls": "measurementControlSurface",
            "status": "measurementStatusPanel", "result": "measurementResultSurface",
            "header": header, "plot": "measurementPlot", "viewport": "plotViewport",
            "divider": "workspaceTopBarDivider", "badge": "workspaceModeBadge",
            "configure": "cableLossReturn",
        }
        names.update({name: name for name in (*actions, *zoom)})
        names.update({f"stage_{key}": f"stage_{key}" for key in stages})
        geometry = {key: _quick_rect(quick_control(window, name)) for key, name in names.items()}
        for surface in ("console", "controls", "result"):
            parent = quick_control(window, names[surface])
            item = _quick_descendant(parent, "measurementSurfaceTitle")
            geometry[f"{surface}Title"] = _quick_rect(item)
        return geometry

    view = window.pages[stage]
    workspace = window.measurement_workspace
    control = view.quick_controls.parentWidget()
    result = view.findChild(QFrame, "measurementResultSurface")
    plot = next(getattr(view, name) for name in ("cable_loss_plot", "driver_plot_widget", "amplifier_plot_widget")
                if hasattr(view, name))
    geometry = {
        "page": _widget_rect(view, window), "left": _widget_rect(view.control_panel, window),
        "console": _widget_rect(view.console.surface, window), "controls": _widget_rect(control, window),
        "status": _widget_rect(window.status_panel, window), "result": _widget_rect(result, window),
        "header": _widget_rect(view.findChild(QFrame, header), window), "plot": _widget_rect(plot, window),
        "divider": _widget_rect(workspace.top_bar_divider, window),
        "badge": _quick_rect(quick_control(window.mode_badge, "workspaceModeBadge"), window.mode_badge, window),
        "configure": _widget_rect(workspace.configuration_btn, window),
    }
    geometry.update({key: _quick_rect(quick_control(plot, key), plot, window) for key in zoom})
    geometry["viewport"] = _quick_rect(quick_control(plot, "plotViewport"), plot, window)
    geometry.update({key: _quick_rect(quick_control(view.quick_controls, key), view.quick_controls, window)
                     for key in actions})
    geometry.update({f"stage_{key}": _quick_rect(quick_control(workspace.rail, f"stage_{key}"),
                                                  workspace.rail, window) for key in stages})
    for key, surface in (("console", view.console.surface), ("controls", control), ("result", result)):
        geometry[f"{key}Title"] = _widget_rect(surface.findChild(QLabel, "measurementSurfaceTitle"), window)
    return geometry


def capture_measurement_states(frontend, window, wizard, stage, output, pump):
    """Use production presentations and fixed controller events, without workers or device I/O."""
    widgets = frontend == "widgets"
    workspace = window.measurement_workspace if widgets else wizard.workspace
    coordinator = window.coordinator if widgets else wizard.coordinator
    controller = coordinator.controller
    kind = MeasurementKind(stage)
    view = window.pages[stage] if widgets else workspace.session
    geometry = {"idle": _geometry(frontend, window, stage)}

    def save(state, widget=None):
        image = widget.grab() if widget is not None else (window.grab() if widgets else window.grabWindow())
        name = f"{stage}-{state}-{frontend}.png"
        if not image.save(str(output / name)):
            raise RuntimeError(f"Cannot save {name}")
        return name

    def set_motion(enabled):
        if widgets:
            window._apply_page_animations(enabled)
            workspace.set_animations_enabled(enabled)
        else:
            wizard.motionEnabled = enabled

    def navigate(key):
        (window.workspace_binding if widgets else workspace).navigate(key)

    def controls():
        adapter = view.quick_controls.adapter if widgets else view.controls
        return {key: getattr(adapter, key) for key in ("statusText", "canStart", "canStop", "canLoad")}

    def record_state(state):
        screenshots[state] = save(state)
        pump()
        states[state] = controls()
        geometry[state] = _geometry(frontend, window, stage)

    paths = coordinator.current_result_paths()
    selection_owner = window if widgets else workspace

    def load_fixture(stage_name, loader):
        directory = getattr(paths, f"{stage_name}_results_dir")
        directory.mkdir(parents=True, exist_ok=True)
        source, = (coordinator.paths.root / "mock_data" / stage_name).glob("20*.json")
        target = directory / source.name
        copy2(source, target)
        loader(selection_owner, str(target))
        return source.name

    if stage == "driver_mapping":
        load_fixture("cable_loss", load_driver_mapping_cable_loss)
        assert view.cable_loss_selection is not None
    elif stage == "amplifier":
        load_fixture("cable_loss", load_amplifier_cable_loss)
        if coordinator.amplifier_driver_mode():
            load_fixture("driver_mapping", load_amplifier_driver_mapping)
            assert view.driver_mapping_selection is not None
        assert view.cable_loss_selection is not None

    samples = [_sample(stage, frequency) for frequency in (1.0, 2.0)]
    states = {"idle": controls()}
    screenshots = {}
    wiring = _capture_wiring(frontend, window, workspace, view, stage, save)
    if stage == "cable_loss":
        filename = load_fixture("cable_loss", load_cable_loss_result)
        source_text = view.cable_loss_source_label.text() if widgets else view.result["source"]
        assert filename in source_text, source_text
        QTest.qWait(360)
        record_state("loaded")
        view.clear_results()
    controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
    try:
        for sample in samples:
            controller.signals.data_update.emit(sample)
        if not widgets:
            view.flush_results()
        # Layout, Agg projection and the scene graph each get a turn before measurement.
        QTest.qWait(360)
        record_state("running")
        if stage == "cable_loss":
            controller._set_state(kind, controller.state.view_state.wait_for_continue())
            pump()
            record_state("waiting-path2")
            controller._set_state(kind, controller.state.view_state.continue_running())
        # Capture the terminal presentation over the same plotted sample. Actual result
        # creation and archiving are exercised by the separate Mock integration suite.
        terminal = controller.state.view_state.finish(MeasurementResultReference("parity", kind, {}))
        controller._set_state(kind, terminal)
        controller.signals.finished.emit()
        QTest.qWait(360)
        record_state("completed")
        controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
        # Publish a deterministic failure after partial data, exercising the real page error handlers.
        message = "Mock: fixture interrupted"
        controller._set_state(kind, controller.state.view_state.fail(message))
        if widgets:
            with patch.object(QMessageBox, "critical"):
                controller.signals.error.emit(message)
        else:
            controller.signals.error.emit(message)
        QTest.qWait(100)
        record_state("failed")
    finally:
        controller._state = ControllerState()
        controller.signals.state_changed.emit(controller.state)

    origin = "driver_mapping" if stage == "cable_loss" else "cable_loss"
    navigate(origin)
    QTest.qWait(240)
    navigate(stage)
    QTest.qWait(240)
    screenshots["revisited"] = save("revisited")
    set_motion(True)
    readout = _capture_readout(frontend, window, view, stage, save) if stage != "cable_loss" else []
    navigate(origin)
    QTest.qWait(MOTION_REVEAL_MS + 60)
    start = monotonic()
    navigate(stage)
    frames = []
    for requested in (0, MOTION_REVEAL_MS // 2, MOTION_REVEAL_MS + 180):
        remaining = requested - round((monotonic() - start) * 1000)
        if remaining > 0:
            QTest.qWait(remaining)
        if requested >= MOTION_REVEAL_MS:
            deadline = monotonic() + 2
            while _reveal_state(frontend, window, workspace)["opacity"] < 1 and monotonic() < deadline:
                QTest.qWait(20)
        handle = workspace.page_reveal_handle() if widgets else None
        content = None if widgets else quick_control(window, "measurementStageContent")
        actual = round((monotonic() - start) * 1000)
        effect = handle.effect() if handle else None
        frames.append({
            "requestedMs": requested, "actualMs": actual,
            "active": handle.is_running() if handle else bool(content and content.opacity() < 1),
            "offsetX": effect.offset() if effect else (content.x() if content else 0),
            "opacity": effect.opacity() if effect else (content.opacity() if content else 1),
            "file": save(f"reveal-{requested:03d}"),
        })
    if frames[-1]["offsetX"] != 0 or frames[-1]["opacity"] != 1:
        raise RuntimeError(f"{frontend}/{stage}: stage reveal did not settle: {frames}")
    navigate(origin)
    QTest.qWait(40)
    navigate(stage)
    interrupted = _reveal_state(frontend, window, workspace)
    set_motion(False)
    navigate(origin)
    navigate(stage)
    pump()
    disabled = _reveal_state(frontend, window, workspace)
    screenshots["motion-disabled"] = save("motion-disabled")
    return {"geometry": geometry, "states": states, "screenshots": screenshots, "reveal": frames,
            "readoutFade": readout, "wiring": wiring, "interruptedReveal": interrupted,
            "disabledReveal": disabled}


def _capture_wiring(frontend, window, workspace, view, stage, save):
    if frontend == "qml":
        click_quick_control(window, "viewCableDiagram")
        QTest.qWait(200)
        if not workspace.wiring.dialogOpen or not quick_control(window, "wiringDiagram").isVisible():
            raise RuntimeError(f"QML {stage} connection diagram did not open")
        result = {"file": save("wiring"), "title": workspace.wiring.title}
        click_quick_control(window, "rejectWiring")
        if workspace.wiring.dialogOpen:
            raise RuntimeError(f"QML {stage} connection diagram did not close")
        return result

    result = {}

    def record_dialog():
        dialog = QApplication.activeModalWidget()
        if dialog is not None:
            try:
                result.update(file=save("wiring", dialog), title=dialog.windowTitle(),
                              clientSize=list(dialog.size().toTuple()))
            finally:
                dialog.reject()

    QTimer.singleShot(200, record_dialog)
    click_quick_control(view.quick_controls, "viewCableDiagram")
    if not result:
        raise RuntimeError(f"Widgets {stage} connection diagram did not open")
    return result


def _capture_readout(frontend, window, view, stage, save):
    host = view.driver_plot_widget if frontend == "widgets" and stage == "driver_mapping" else window
    if frontend == "widgets" and stage == "amplifier":
        host = view.amplifier_plot_widget
    click_quick_control(host, "plotPreviousFrequency")
    # Signal delivery can synchronously render Agg; timestamp the animation after that action returns.
    start = monotonic()
    frames = []
    for requested in (0, MOTION_DATA_MS // 2, MOTION_DATA_MS + 220):
        remaining = requested - round((monotonic() - start) * 1000)
        if remaining > 0:
            QTest.qWait(remaining)
        if frontend == "widgets":
            effect = view.readout._content_effect
            opacity = effect.opacity() if effect is not None else 1
        else:
            opacity = quick_control(window, "measurementReadoutContent").opacity()
        actual = round((monotonic() - start) * 1000)
        frames.append({"requestedMs": requested, "actualMs": actual, "opacity": opacity,
                       "file": save(f"readout-{requested:03d}")})
    if frames[0]["opacity"] >= 1 or frames[-1]["opacity"] != 1:
        raise RuntimeError(f"{frontend}/{stage}: readout fade did not start or settle: {frames}")
    click_quick_control(host, "plotNextFrequency")
    QTest.qWait(MOTION_DATA_MS + 140)
    return frames


def _reveal_state(frontend, window, workspace):
    if frontend == "widgets":
        handle = workspace.page_reveal_handle()
        effect = handle.effect() if handle else None
        return {"offsetX": effect.offset() if effect else 0, "opacity": effect.opacity() if effect else 1}
    content = quick_control(window, "measurementStageContent")
    return {"offsetX": content.x(), "opacity": content.opacity()}


def _sample(stage, frequency):
    offset = frequency / 10
    if stage == "cable_loss":
        return {"frequency": frequency, "cable_losses": {f"cable{n}": n + offset for n in range(1, 5)}}
    if stage == "driver_mapping":
        sweep = {"input_power_sg": [-20, -15, -10], "output_power_driver": [-2, 3, 8 + offset],
                 "gain": [18, 18, 18 + offset]}
    else:
        sweep = {"input_power_dut": [-10, -5, 0], "output_power_dut": [12, 17, 21 + offset],
                 "gain": [22, 22, 21 + offset], "efficiency": [2, 3, 5 + offset], "dc_power": [10, 11, 12]}
    return {"frequency": frequency, "sweep_data": sweep}


def compare_measurement_states(widgets, qml):
    left = widgets["measurementParity"]
    right = qml["measurementParity"]
    result = {}
    for state, widgets_geometry in left["geometry"].items():
        result[state] = {}
        for key, expected in widgets_geometry.items():
            actual = right["geometry"][state][key]
            delta = [round(b - a, 2) for a, b in zip(expected, actual, strict=True)]
            result[state][key] = {"widgets": expected, "qml": actual, "delta": delta,
                                  "withinTolerance": max(map(abs, delta)) <= 2}
    return {"tolerance": 2, "geometry": result, "controlStatesEqual": left["states"] == right["states"]}
