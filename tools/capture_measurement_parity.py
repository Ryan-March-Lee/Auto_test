"""Measurement-specific samplers for capture_qml_widget_baseline.py."""

from shutil import copy2
from time import monotonic
from unittest.mock import patch

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QMessageBox, QPushButton

from application.dto.measurement_events import RecoveryProgressEvent
from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_state import (
    MeasurementKind, MeasurementResultReference, MeasurementStatus, MeasurementViewState,
)
from presentation.qt.stage_result_loading import (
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

#: 线损总览带的三行统计字段与 Widgets 显示文本一一对应。
_READOUT_FIELDS = ("maximum", "minimum", "average")


def _qml_number_text(value):
    """QML ``String(number)`` 的显示文本；整数频点在 QML 里补一个 ``.0``。"""
    number = float(value)
    return f"{int(number)}.0" if number.is_integer() else repr(number)


def _readout_facts(frontend, view):
    """两端读数条的显示事实：当前频点、单位、四个读数与浏览状态。

    Widgets 的 ``MeasurementReadout`` 与独立 QML 会话的 ``result`` 都从同一共享缓存
    派生；这里按**显示文本**记录，比较的是用户看到的内容而不是内部数值类型。
    """
    if frontend == "widgets":
        readout = view.readout
        return {
            "frequency": readout.frequency_text(),
            "unit": readout.unit_text(),
            "metrics": [[metric.label, metric.value, metric.unit] for metric in readout.metrics()],
            "browsing": bool(view.realtime_buffer.user_browsing),
        }
    result = view.result
    frequencies = result.get("frequencies") or ()
    return {
        "frequency": _qml_number_text(result.get("current", 0.0)) if frequencies else "—",
        "unit": "GHz" if frequencies else "",
        "metrics": [
            [metric["label"], metric["value"], metric["unit"]] for metric in result["metrics"]
        ],
        "browsing": bool(result.get("browsing", False)),
    }


def _driver_business(frontend, view):
    """驱动映射的校准选择、控制台检查行与读数事实（同一共享选择/缓存派生）。"""
    if frontend == "widgets":
        return {
            "loadTooltip": view.load_data_btn.toolTip(),
            "checks": [
                [check.label, check.state.value, check.detail] for check in view.console.checks()
            ],
            "readout": _readout_facts(frontend, view),
        }
    return {
        "loadTooltip": view.loadToolTip,
        "checks": [
            [check["label"], check["state"], check["detail"]]
            for check in view.console["checks"]
        ],
        "readout": _readout_facts(frontend, view),
    }


def _cable_business(frontend, view):
    """两侧各自显示的线损业务事实；同一共享快照派生，按显示文本记录。"""
    if frontend == "widgets":
        monitor = view.cable_loss_monitor
        overview = [
            {"label": monitor.cell(index).name_text(),
             **{field: monitor.value_text(index, field) for field in _READOUT_FIELDS}}
            for index in range(monitor.cell_count())
        ]
        return {
            "overview": overview,
            "source": view.cable_loss_source_label.text(),
            "summary": view.cable_loss_summary_label.text(),
            "points": view.point_count(),
        }
    result = view.result
    return {
        "overview": [
            {"label": item["label"], **{field: item[field] for field in _READOUT_FIELDS}}
            for item in result["overview"]
        ],
        "source": result["source"],
        "summary": result["summary"],
        "points": len(result["frequencies"]),
    }


def _current_frequency(frontend, view):
    """当前显示频点；没有测量结果时为 0，目标带因此为空。"""
    if frontend == "widgets":
        record = view.realtime_buffer.current() or {}
        return record.get("frequency", 0.0)
    return view.result.get("current", 0.0)


def _band_facts(frontend, view, frequency):
    """共享结果持有的压缩目标带；两端都从同一 ``AmplifierResults`` 只读视图取。"""
    bands = (view.realtime_buffer.bands_for(frequency) if frontend == "widgets"
             else view.target_bands_for(frequency))
    return [[band.panel, round(float(band.low), 6), round(float(band.high), 6), band.label]
            for band in bands]


def _archival_facts(view):
    """终止事件后的归档提示：标题、说明、语气与是否可补生成。"""
    summary = getattr(view, "_archival_summary", None)
    if summary is None:
        return {"headline": "", "detail": "", "tone": "", "canRegenerate": False}
    return {"headline": summary.headline, "detail": summary.detail,
            "tone": summary.tone, "canRegenerate": bool(summary.can_regenerate)}


def _amplifier_business(frontend, view, driver_mode):
    """功放页的驱放模式、校准来源、读数、目标带与归档提示（同一共享事实）。"""
    tooltip = view.load_data_btn.toolTip() if frontend == "widgets" else view.loadToolTip
    return {
        "driverMode": bool(driver_mode),
        "loadTooltip": tooltip,
        "readout": _readout_facts(frontend, view),
        "targetBands": _band_facts(frontend, view, _current_frequency(frontend, view)),
        "archival": _archival_facts(view),
    }


def _status_messages(frontend, window, workspace):
    """状态行最近消息；两端共用同一消息语义，用于逐状态核对新增日志。"""
    panel = window.status_panel if frontend == "widgets" else workspace.status
    return tuple(panel.messages() if frontend == "widgets" else panel.messages_list)


def _result_region(frontend, window, view, key, stage="cable_loss"):
    """结果区取帧：文本读数与图表各自抓一张，不以整窗截图冒充同一取帧时刻。"""
    if frontend == "widgets":
        if stage == "cable_loss":
            widget = view.cable_loss_monitor if key == "text" else view.cable_loss_plot
        elif stage == "amplifier":
            widget = view.readout if key == "text" else view.amplifier_plot_widget
        else:
            widget = view.readout if key == "text" else view.driver_plot_widget
        return widget.grab()
    image = window.grabWindow()
    text_name = "cableLossMonitor" if stage == "cable_loss" else "measurementReadout"
    item = quick_control(window, text_name if key == "text" else "measurementPlot")
    left, top, width, height = _quick_rect(item)
    scale = image.width() / max(1, window.width())
    return image.copy(QRect(round(left * scale), round(top * scale),
                            round(width * scale), round(height * scale)))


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
    driver_mode = coordinator.amplifier_driver_mode() if stage == "amplifier" else None
    geometry = {"idle": _geometry(frontend, window, stage)}

    def clear_hover():
        """把指针移出控件再取帧：QML 的悬停 tooltip 不得混入静态证据帧。"""
        QCursor.setPos(window.screen().availableGeometry().bottomRight())
        QTest.mouseMove(window, QPoint(window.width() - 2, 2))
        pump(5)

    def save(state, widget=None):
        clear_hover()
        image = widget.grab() if widget is not None else (window.grab() if widgets else window.grabWindow())
        name = f"{stage}-{state}-{frontend}.png"
        if not image.save(str(output / name)):
            raise RuntimeError(f"Cannot save {name}")
        return name

    def save_window(state, qwindow):
        clear_hover()
        image = qwindow.grabWindow()
        if image.isNull():
            raise RuntimeError(f"Cannot grab window for {state}")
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

    history_marker = [len(_status_messages(frontend, window, workspace))]

    def record_state(state):
        pump()
        # QML 宿主与控件绑定在下一个呈现节拍才落到画面上，先等一帧再取图。
        QTest.qWait(120)
        screenshots[state] = save(state)
        states[state] = controls()
        appended = ()
        if stage in ("cable_loss", "driver_mapping", "amplifier"):
            messages = _status_messages(frontend, window, workspace)
            appended = messages[history_marker[0]:]
            history_marker[0] = len(messages)
        if stage == "cable_loss":
            business[state] = {**_cable_business(frontend, view), "controls": states[state],
                               "statusMessages": list(appended)}
            width_frames[state] = readout_frames(state)
        elif stage == "driver_mapping":
            business[state] = {**_driver_business(frontend, view), "controls": states[state],
                               "statusMessages": list(appended)}
        elif stage == "amplifier":
            business[state] = {**_amplifier_business(frontend, view, driver_mode),
                               "controls": states[state], "statusMessages": list(appended)}
            width_frames[state] = readout_frames(state)
        geometry[state] = _geometry(frontend, window, stage)

    def readout_frames(state):
        # 文本与图表各自取帧：同一共享快照，但绘制路径不同，取证时刻分别记录。
        origin = monotonic()
        records = {}
        for key, wait_ms, condition in (
            ("text", 0, "整窗截图与落定等待后抓取总览带文本帧（相对状态记录起点）"),
            ("chart", 160, "同一记录起点等待 160 ms 后抓取曲线区图表帧"),
        ):
            remaining = wait_ms - round((monotonic() - origin) * 1000)
            if remaining > 0:
                QTest.qWait(remaining)
            pump()
            image = _result_region(frontend, window, view, key, stage)
            name = f"{stage}-{state}-{key}-{frontend}.png"
            if not image.save(str(output / name)):
                raise RuntimeError(f"Cannot save {name}")
            records[key] = {"file": name, "capturedAtMs": round((monotonic() - origin) * 1000),
                            "condition": condition}
        return records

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
    if stage == "cable_loss":
        business = {"idle": {**_cable_business(frontend, view), "controls": controls()}}
    elif stage == "amplifier":
        business = {"idle": {**_amplifier_business(frontend, view, driver_mode),
                             "controls": controls()}}
    else:
        business = {}
    screenshots = {}
    width_frames = {}
    # 校准选择后的静态态：来源 tooltip、控制台检查行与读数在开始运行前留一帧。
    if stage in ("driver_mapping", "amplifier"):
        record_state("selected")
    wiring = _capture_wiring(frontend, window, workspace, view, stage, save)
    if stage == "cable_loss":
        filename = load_fixture("cable_loss", load_cable_loss_result)
        source_text = view.cable_loss_source_label.text() if widgets else view.result["source"]
        assert filename in source_text, source_text
        QTest.qWait(360)
        record_state("loaded")
        view.clear_results()
        # 清空后 QML 图表在下一个绘制节拍发布空帧；取“开始”截面前等它落定。
        QTest.qWait(200)
    recovery = None
    controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
    try:
        if stage == "cable_loss":
            # 开始：控制面进入运行态但还没有频点，总览带回到“—”。
            pump()
            record_state("started")
            controller.signals.data_update.emit(samples[0])
            if not widgets:
                view.flush_results()
            QTest.qWait(120)
            record_state("first-point")
            controller.signals.data_update.emit(samples[1])
            if not widgets:
                view.flush_results()
            QTest.qWait(240)
            record_state("running")
            # 路径切换：等待路径 2 接线确认，确认后回到运行态。
            controller._set_state(kind, controller.state.view_state.wait_for_continue())
            pump()
            record_state("waiting-path2")
            controller._set_state(kind, controller.state.view_state.continue_running())
            pump()
            record_state("path2-resumed")
        else:
            for sample in samples:
                controller.signals.data_update.emit(sample)
            if not widgets:
                view.flush_results()
            # Layout, Agg projection and the scene graph each get a turn before measurement.
            QTest.qWait(360)
            record_state("running")
            if stage == "amplifier":
                # 恢复中：恢复窗生命周期与页面运行态并存，随后再签收停止态。
                recovery = _capture_recovery(
                    frontend, window, workspace, view, controller, save_window, pump,
                )
                reason = "用户停止主功放测量"
                controller._set_state(kind, controller.state.view_state.stop(reason, stopping=True))
                pump()
                record_state("stopping")
                controller._set_state(kind, controller.state.view_state.stop(reason))
                controller.signals.stopped.emit(reason)
                pump()
                record_state("stopped")
                # 采集只模拟终止提示，不伪造正式归档结果；重启完成态从干净提示开始。
                view._clear_archival_summary()
                # 归档终态：重新进入运行并正常完成，完成态保留读数、曲线与压缩目标带。
                controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
                for sample in samples:
                    controller.signals.data_update.emit(sample)
                if not widgets:
                    view.flush_results()
                QTest.qWait(360)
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
    if stage == "amplifier":
        # 切回页面：归档/终止后的画面保留读数、曲线与压缩目标带，按完整状态签收。
        record_state("revisited")
    else:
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

    if stage == "cable_loss":
        # 停止：先有部分曲线，再进入“正在停止”和“已停止”两帧，最后放行归档钩子。
        view.clear_results()
        pump()
        controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
        controller.signals.data_update.emit(samples[0])
        if not widgets:
            view.flush_results()
        QTest.qWait(160)
        reason = "用户停止线损测量"
        controller._set_state(kind, controller.state.view_state.stop(reason, stopping=True))
        pump()
        record_state("stopping")
        controller._set_state(kind, controller.state.view_state.stop(reason))
        controller.signals.stopped.emit(reason)
        pump()
        record_state("stopped")
        controller._state = ControllerState()
        controller.signals.state_changed.emit(controller.state)

    return {"geometry": geometry, "states": states, "business": business,
            "screenshots": screenshots, "readoutFrames": width_frames, "reveal": frames,
            "readoutFade": readout, "wiring": wiring, "interruptedReveal": interrupted,
            "disabledReveal": disabled, "recovery": recovery}


def _dialog_actions(buttons):
    """按钮文本与主/次层级；查看态只有一个主操作。"""
    return [{"text": button.text(), "primary": button.property("variant") == "primary"}
            for button in buttons]


#: 查看动作已签收为“只读意图”的阶段。功放页由 F8 按 D-217 接受差异：Widgets 的
#: “查看接线图”仍与启动确认共用单图对话框，QML 已是只读预览；采集照常记录接线事实
#: （title/confirmation/actions/size）供双端语义比较，但不作为失败条件，避免已登记
#: 的差异挡住 F8 的必需采集命令。
VIEW_SEMANTICS_SIGNED_STAGES = frozenset({"cable_loss", "driver_mapping"})


def _require_view_semantics(frontend, stage, result):
    """已签收阶段：查看态必须是只读、单一“关闭”主操作。"""
    if stage in VIEW_SEMANTICS_SIGNED_STAGES and (
        result["confirmation"] or len(result["actions"]) != 1
        or result["actions"][0]["text"] != "关闭"
    ):
        raise RuntimeError(f"{frontend} {stage} view opened the confirmation actions: {result}")


def _capture_wiring(frontend, window, workspace, view, stage, save):
    if frontend == "qml":
        click_quick_control(window, "viewCableDiagram")
        QTest.qWait(200)
        if not workspace.wiring.dialogOpen or not quick_control(window, "wiringDiagram").isVisible():
            raise RuntimeError(f"QML {stage} connection diagram did not open")
        reject = quick_control(window, "rejectWiring")
        accept = quick_control(window, "acceptWiring")
        actions = [{"text": reject.property("text"),
                    "primary": bool(reject.property("highlighted"))}]
        if accept.isVisible():
            actions.append({"text": accept.property("text"),
                            "primary": bool(accept.property("highlighted"))})
        dialog = window.findChild(QObject, "measurementWiringDialog")
        if dialog is None:
            raise RuntimeError(f"QML {stage} wiring dialog item is missing")
        result = {"file": save("wiring"), "title": workspace.wiring.title,
                  "confirmation": bool(workspace.wiring.confirmation), "actions": actions,
                  "size": [round(dialog.property("width")), round(dialog.property("height"))]}
        click_quick_control(window, "rejectWiring")
        if workspace.wiring.dialogOpen:
            raise RuntimeError(f"QML {stage} connection diagram did not close")
        _require_view_semantics(frontend, stage, result)
        return result

    result = {}

    def record_dialog():
        dialog = QApplication.activeModalWidget()
        if dialog is not None:
            try:
                buttons = dialog.findChildren(QPushButton)
                result.update(
                    file=save("wiring", dialog), title=dialog.windowTitle(),
                    confirmation=not getattr(dialog, "view_only", True),
                    actions=_dialog_actions(buttons),
                    size=list(dialog.size().toTuple()),
                )
            finally:
                dialog.reject()

    QTimer.singleShot(200, record_dialog)
    click_quick_control(view.quick_controls, "viewCableDiagram")
    if not result:
        raise RuntimeError(f"Widgets {stage} connection diagram did not open")
    _require_view_semantics(frontend, stage, result)
    return result


_RECOVERY_ITEMS = ("recoveryPhase", "recoveryAttempt", "recoveryMessage",
                   "recoveryProgress", "stopRecoveryMeasurement")


def _recovery_geometry(host):
    """恢复窗自身的内容区与关键控件矩形；两端共用同一 QML 窗口实现。"""
    geometry = {"window": [0, 0, host.width(), host.height()]}
    for name in _RECOVERY_ITEMS:
        item = quick_control(host, name)
        point = item.mapToScene(QPointF())
        geometry[name] = [round(point.x(), 2), round(point.y(), 2),
                          round(item.width(), 2), round(item.height(), 2)]
    return geometry


def _recovery_facts(recovery):
    """恢复窗对外显示的事实与停止按钮状态。"""
    window = recovery.window
    button = quick_control(window, "stopRecoveryMeasurement") if window is not None else None
    return {
        "title": window.property("title") if window is not None else "",
        "phaseText": recovery.phaseText, "supply": recovery.supply,
        "message": recovery.message, "total": recovery.total, "done": recovery.done,
        "attempt": recovery.attempt, "stopping": recovery.stopping,
        "buttonText": button.property("text") if button is not None else "",
        "buttonEnabled": bool(button.property("enabled")) if button is not None else False,
        "visible": bool(window.isVisible()) if window is not None else False,
    }


def _capture_recovery(frontend, window, workspace, view, controller, save_window, pump):
    """恢复窗生命周期：阶段推进、停止、恢复完成清空、迟到事件与关闭拦截。"""
    recovery = view._recovery
    run_id = "parity-amplifier-run"
    kind = MeasurementKind.AMPLIFIER
    previous_run_id = controller._active_run_id
    controller._active_run_id = run_id
    controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
    signal = getattr(controller.signals, "recovery_progress", None)
    if signal is None:
        raise RuntimeError(f"{frontend}: controller has no recovery_progress signal")
    geometry, facts, screenshots = {}, {}, {}

    def send(phase, **fields):
        signal.emit(RecoveryProgressEvent(
            run_id=fields.pop("run_id", run_id), phase=phase,
            supply_id=fields.pop("supply_id", ""), message=fields.pop("message", ""),
            done=fields.pop("done", 0), total=fields.pop("total", 0),
            device_kind=fields.pop("device_kind", "power_supply"),
            attempt=fields.pop("attempt", 0),
        ))

    def record(name):
        pump()
        QTest.qWait(180)
        screenshots[name] = save_window(f"recovery-{name}", recovery.window)
        facts[name] = _recovery_facts(recovery)
        geometry[name] = _recovery_geometry(recovery.window)

    send("reconnecting", supply_id="DP8B1519", message="正在重新连接电源", attempt=0)
    record("reconnecting")
    send("scanning", supply_id="DP8B1519", message="正在搜索电源地址", attempt=2, done=1, total=4)
    record("scanning")
    send("verifying", supply_id="DP8B1519", message="正在复核恢复结果", attempt=2, done=3, total=4)
    record("verifying")
    controller._set_state(kind, controller.state.view_state.stop("用户停止主功放测量", stopping=True))
    record("stopping")
    send("recovered")
    record("recovered")
    # 迟到事件：run_id 不属于当前运行，恢复窗必须保持隐藏。
    send("reconnecting", run_id="parity-stale-run", supply_id="DP8B1519",
         message="正在重新连接电源", attempt=1)
    stale_ignored = not recovery.window.isVisible()
    controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
    send("scanning", supply_id="DP8B1519", message="正在搜索电源地址", attempt=2, done=1, total=4)
    record("resent")
    window_before = recovery.window.isVisible()
    closed = recovery.window.close()
    close_rejected = window_before and not closed and recovery.window.isVisible()
    recovery.clear()
    controller._active_run_id = previous_run_id
    controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))
    return {"geometry": geometry, "facts": facts, "screenshots": screenshots,
            "staleIgnored": stale_ignored, "closeRejected": close_rejected}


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
                       "facts": _readout_facts(frontend, view),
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
    record = {"frequency": frequency, "sweep_data": sweep}
    if stage == "amplifier":
        # 压缩目标带来自共享结果：实时点自带小信号增益与压缩类型，E10 的
        # ``AmplifierResults.store`` 据此计算目标带，两端读取同一份只读视图。
        record.update(small_signal_gain_db=12.0 + offset, compression_type="1db")
    return record


#: 已登记的展示差异：失败提示与“已选择校准输入”两句状态行措辞。
#: 只影响状态行日志文本，不影响同一失败事实（状态文本、保留曲线、按钮可用性）与
#: 同一校准来源（文件名、测量时间、tooltip、控制台检查行）的比较。
STATUS_MESSAGE_EXCEPTIONS = {"failed", "selected"}


def _fade_summary(left, right):
    """读数淡入帧：同一取帧序列、同一显示事实，起点与终点的透明度相位一致。"""
    if not left and not right:
        return {}, True
    frames = {}
    for index in range(max(len(left), len(right))):
        expected = left[index] if index < len(left) else {}
        actual = right[index] if index < len(right) else {}
        frames[str(index)] = {
            "requestedMs": {"widgets": expected.get("requestedMs"), "qml": actual.get("requestedMs"),
                            "same": expected.get("requestedMs") == actual.get("requestedMs")},
            "actualMs": {"widgets": expected.get("actualMs"), "qml": actual.get("actualMs")},
            "opacity": {"widgets": expected.get("opacity"), "qml": actual.get("opacity")},
            "facts": {"widgets": expected.get("facts"), "qml": actual.get("facts"),
                      "equal": expected.get("facts") == actual.get("facts")},
        }
    equal = (
        len(left) == len(right)
        and all(item["requestedMs"]["same"] and item["facts"]["equal"] for item in frames.values())
        and bool(left) and left[0]["opacity"] < 1 and left[-1]["opacity"] == 1
        and right[0]["opacity"] < 1 and right[-1]["opacity"] == 1
    )
    return frames, equal


def _wiring_summary(left, right):
    fields = ("title", "confirmation", "actions")
    detail = {field: {"widgets": left.get(field), "qml": right.get(field),
                      "equal": left.get(field) == right.get(field)} for field in fields}
    size = {"widgets": left.get("size"), "qml": right.get("size"),
            "delta": [round(b - a, 2) for a, b in zip(left.get("size", ()), right.get("size", ()), strict=False)]
            if left.get("size") and right.get("size") else None}
    equal = (
        all(item["equal"] for item in detail.values())
        and size["delta"] is not None and max(map(abs, size["delta"])) <= 2
        and left.get("actions") and len(left["actions"]) == 1
    )
    detail["size"] = size
    return detail, equal


def _reveal_summary(left, right):
    """切页关键帧：同一取帧目标序列，起点 10px/0 透明度，终点归零，中间帧可见。"""
    def shape(frames):
        return (
            [frame["requestedMs"] for frame in frames],
            round(frames[0]["offsetX"], 2), round(frames[0]["opacity"], 2),
            round(frames[-1]["offsetX"], 2), round(frames[-1]["opacity"], 2),
            all(0 < frame["opacity"] < 1 for frame in frames[1:-1]),
        )

    equal = bool(left) and bool(right) and shape(left) == shape(right)
    return {"widgets": shape(left), "qml": shape(right),
            "actualMs": {"widgets": [frame["actualMs"] for frame in left],
                         "qml": [frame["actualMs"] for frame in right]},
            "equal": equal}, equal


def _recovery_summary(left, right):
    """恢复中：同一 QML 恢复窗的阶段事实与关键矩形，冲突/迟到/关闭策略一并比较。"""
    if not left and not right:
        return {}, True
    left = left or {}
    right = right or {}
    geometry = {}
    for state, expected in (left.get("geometry") or {}).items():
        actual = (right.get("geometry") or {}).get(state) or {}
        geometry[state] = {}
        for key, value in expected.items():
            qml = actual.get(key)
            delta = ([round(b - a, 2) for a, b in zip(value, qml, strict=False)]
                     if qml is not None else None)
            geometry[state][key] = {"widgets": value, "qml": qml, "delta": delta,
                                    "withinTolerance": delta is not None and max(map(abs, delta)) <= 2}
    facts = {}
    for state, expected in (left.get("facts") or {}).items():
        actual = (right.get("facts") or {}).get(state) or {}
        facts[state] = {
            field: {"widgets": value, "qml": actual.get(field), "equal": value == actual.get(field)}
            for field, value in expected.items()
        }
    equal = (
        list(left.get("geometry") or {}) == list(right.get("geometry") or {})
        and list(left.get("facts") or {}) == list(right.get("facts") or {})
        and all(item["withinTolerance"] for state in geometry.values() for item in state.values())
        and all(item["equal"] for state in facts.values() for item in state.values())
        and left.get("staleIgnored") == right.get("staleIgnored")
        and left.get("closeRejected") == right.get("closeRejected")
    )
    return {"tolerance": 2, "geometry": geometry, "facts": facts,
            "staleIgnored": {"widgets": left.get("staleIgnored"), "qml": right.get("staleIgnored")},
            "closeRejected": {"widgets": left.get("closeRejected"), "qml": right.get("closeRejected")},
            "equal": equal}, equal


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
    facts = {}
    for state, expected in left["business"].items():
        actual = right["business"][state]
        facts[state] = {
            field: {"widgets": expected.get(field), "qml": actual.get(field),
                    "equal": expected.get(field) == actual.get(field)}
            for field in set(expected) | set(actual)
        }
    frames = {}
    for state, expected in left["readoutFrames"].items():
        actual = right["readoutFrames"][state]
        frames[state] = {
            key: {"widgets": expected[key], "qml": actual[key],
                  "sameCondition": expected[key]["condition"] == actual[key]["condition"]}
            for key in expected
        }
    fade, fade_equal = _fade_summary(left.get("readoutFade") or [], right.get("readoutFade") or [])
    wiring, wiring_equal = _wiring_summary(left.get("wiring") or {}, right.get("wiring") or {})
    reveal, reveal_equal = _reveal_summary(left.get("reveal") or [], right.get("reveal") or [])
    recovery, recovery_equal = _recovery_summary(left.get("recovery"), right.get("recovery"))
    return {"tolerance": 2, "geometry": result, "controlStatesEqual": left["states"] == right["states"],
            "statesEqual": list(left["geometry"]) == list(right["geometry"]),
            "business": facts,
            "businessEqual": all(
                item["equal"]
                for state, fields in facts.items()
                for field, item in fields.items()
                if not (state in STATUS_MESSAGE_EXCEPTIONS and field == "statusMessages")
            ),
            "statusMessageExceptions": sorted(STATUS_MESSAGE_EXCEPTIONS),
            "readoutFrames": frames,
            "readoutFrameConditionsEqual": all(
                item["sameCondition"] for state in frames.values() for item in state.values()
            ),
            "readoutFade": fade,
            "readoutFadeEqual": fade_equal,
            "wiring": wiring,
            "wiringEqual": wiring_equal,
            "reveal": reveal,
            "revealEqual": reveal_equal,
            "recovery": recovery,
            "recoveryEqual": recovery_equal}
