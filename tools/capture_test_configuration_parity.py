"""Capture the production test-configuration page at the five phase-1 states.

The phase-1 test-configuration sign-off needs paired Widgets/QML screenshots,
critical rectangles, focus/navigation order and five business states (default,
no driver, multi-segment scan, invalid input, frozen read-only).

Both production entries render the same ``TestConfigurationForm.qml``: the
hybrid Widgets window hosts it in a ``QuickHost`` (QQuickWidget) while the
independent window loads it directly.  Geometry and visible facts are therefore
read from the Quick scene on both sides, with the hybrid host offset translated
into native-window coordinates.  The module is imported by the child process
that ``tools/capture_qml_widget_baseline.py`` builds.
"""

import re
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtTest import QTest
from time import monotonic

from tests.support.quick_controls import quick_control

READ_ONLY_REASON = "当前配置来自 1.0 编辑文档，仅可查看，不能修改或保存"
INVALID_FREQUENCY_STOP = "5.05"
RESTORED_FREQUENCY_STOP = "2"

QML_KEY_ALIASES = {
    "configurationBack": "back",
    "configurationSave": "save",
    "configurationFinalize": "finalize",
    "compressionCombo": "compression",
    "attenuatorCombo": "attenuator",
}

SCAN_KEYS = ("start_power", "step", "stop_power")
FREQUENCY_KEYS = ("freq_start", "freq_step", "freq_stop", "freq_extra")
BASE_FORM_KEYS = {
    "freq_start", "freq_step", "freq_stop", "freq_extra", "addScanPlan",
    "rebuildScanPlan", "compression", "attenuator", "max_input_power",
    "driver_gain", "driver_max_input_power", "back", "save", "finalize",
}


def _is_form_key(key):
    if key in BASE_FORM_KEYS:
        return True
    return re.fullmatch(r"scan_\d+_(?:start_power|step|stop_power|delete)", key) is not None


def _item_key(item):
    name = item.objectName()
    if name.endswith("Input"):
        return name[: -len("Input")]
    if name.startswith("scanDelete_"):
        return f"scan_{name[len('scanDelete_'):]}_delete"
    return QML_KEY_ALIASES.get(name, name)


def capture_test_configuration_states(frontend, window, wizard, output, pump,
                                      run_discovery, continue_from_discovery):
    """Record the five states plus the tab order of each state."""
    qml = frontend == "qml"
    page = None if qml else window.test_config_page
    # Scene provider and native-window offset for rectangle measurement.
    if qml:
        host = window
        offset = QPointF(0, 0)
        active_focus = lambda: window.activeFocusItem()  # noqa: E731
        tab_target = window
    else:
        host = page._quick_form.parent()
        offset = QPointF(host.mapTo(window, QPoint(0, 0)))
        active_focus = lambda: host.quickWindow().activeFocusItem()  # noqa: E731
        tab_target = host

    states = {}

    def control(name):
        return quick_control(host, name)

    def native_rect(widget):
        return QRectF(widget.mapTo(window, QPoint()), widget.size())

    def rect(item):
        bounds = item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        bounds.translate(offset)
        return bounds

    def grab(name):
        pump(5)
        # Keep the evidence free of the focus ring/frame left by the previous tab walk.
        # The form root is never disabled, so it can take focus in the read-only state too.
        # The hybrid QQuickWidget keeps its last rendered frame until the event loop
        # repaints, so wait for one more frame before grabbing the native window.
        control("testConfigurationForm").forceActiveFocus()
        QTest.qWait(30)
        pump(5)
        focused = active_focus()
        if focused is None or focused.objectName() != "testConfigurationForm":
            raise RuntimeError(
                f"Could not park focus before {name}: "
                f"{focused.objectName() if focused is not None else None}")
        if not qml:
            # The hybrid tab chain walks through the native stage rail, which keeps
            # its QML stage item focused and paints a focus frame into the next grab.
            rail = window.measurement_workspace.rail
            if rail.quickWindow().activeFocusItem() is not None:
                rail.rootObject().forceActiveFocus()
                QTest.qWait(30)
                pump(5)
        path = output / f"test-configuration-{name}-{frontend}.png"
        image = window.grabWindow() if qml else window.grab()
        if image.isNull() or not image.save(str(path)):
            raise RuntimeError(f"Could not save {path}")
        return path.name

    def scan_count():
        return int(wizard.test.scanCount) if qml else len(page.power_scan_plan_rows)

    def geometry():
        if qml:
            top_bar = control("workspaceTopBarDivider").parent().parent()
            result = {"topBar": rect(top_bar)}
        else:
            result = {"topBar": native_rect(window.measurement_workspace.top_bar)}
        result["form"] = rect(control("testConfigurationForm"))
        result["scroll"] = rect(control("testConfigurationScrollView"))
        result["dutGroup"] = rect(control("testConfigurationDutGroup"))
        result["frequencyTitle"] = rect(control("frequencySweepTitle"))
        result["frequencyPlanNumber"] = rect(control("frequencyPlanNumber"))
        for key in FREQUENCY_KEYS:
            result[key] = rect(control(f"{key}Input"))
        result["frequencyPreview"] = rect(control("frequencyPreview"))
        result["frequencySummary"] = rect(control("frequencySummary"))
        result["addScanPlan"] = rect(control("addScanPlan"))
        rebuild = control("rebuildScanPlan")
        if rebuild.isVisible():
            result["rebuildScanPlan"] = rect(rebuild)
        for index in range(scan_count()):
            result[f"scan_{index}_number"] = rect(control(f"scanPlanNumber_{index}"))
            for key in SCAN_KEYS:
                result[f"scan_{index}_{key}"] = rect(control(f"scan_{index}_{key}Input"))
            result[f"scan_{index}_delete"] = rect(control(f"scanDelete_{index}"))
            result[f"scan_{index}_preview"] = rect(control(f"scanPreview_{index}"))
        result["scanSummary"] = rect(control("scanSummary"))
        result["compression"] = rect(control("compressionCombo"))
        result["attenuator"] = rect(control("attenuatorCombo"))
        result["maxInputPower"] = rect(control("max_input_powerInput"))
        driver = control("testConfigurationDriverGroup")
        if driver.isVisible():
            result["driverGroup"] = rect(driver)
            result["driverGain"] = rect(control("driver_gainInput"))
            result["driverMaxInputPower"] = rect(control("driver_max_input_powerInput"))
        result["instrumentGroup"] = rect(control("testConfigurationInstrumentGroup"))
        result["runStatus"] = rect(control("runStatusLabel"))
        read_only = control("testConfigurationReadOnlyNotice")
        if read_only.isVisible():
            result["readOnlyNotice"] = rect(read_only)
        simulation = control("testConfigurationSimulationNotice")
        if simulation.isVisible():
            result["simulationNotice"] = rect(simulation)
        result["actionBar"] = rect(control("configurationActionBar"))
        result["saveHint"] = rect(control("configurationSaveHint"))
        result["back"] = rect(control("configurationBack"))
        result["save"] = rect(control("configurationSave"))
        finalize = control("configurationFinalize")
        if finalize.isVisible():
            result["finalize"] = rect(finalize)
        return {key: [round(value, 3) for value in bounds.getRect()]
                for key, bounds in result.items()}

    def field_texts():
        fields = {key: str(control(f"{key}Input").property("text") or "")
                  for key in FREQUENCY_KEYS + ("max_input_power",
                                               "driver_gain", "driver_max_input_power")}
        for index in range(scan_count()):
            for key in SCAN_KEYS:
                fields[f"scan_{index}_{key}"] = str(
                    control(f"scan_{index}_{key}Input").property("text") or "")
        return fields

    def facts():
        if qml:
            previews = wizard.test.previews
            frequency_warning = bool(previews["frequencyWarning"])
            scan_warning = [bool(value) for value in previews["scanWarning"]]
            summary_warning = bool(previews["summaryWarning"])
            form_errors = list(wizard.test.form_adapter().validation_errors())
            read_only = bool(wizard.test.read_only_reason)
            driver = bool(wizard.test.driver_mode_requested())
        else:
            frequency_warning = page.freq_summary.property("tone") == "warning"
            scan_warning = [row.preview.property("tone") == "warning"
                            for row in page.power_scan_plan_rows]
            summary_warning = page.power_scan_summary.property("tone") == "warning"
            form_errors = list(page.form_adapter.validation_errors())
            read_only = bool(page.read_only_reason)
            driver = bool(page.driver_mode_requested())
        return {
            "previews": {
                "frequencyPreview": str(control("frequencyPreview").property("text") or ""),
                "frequencySummary": str(control("frequencySummary").property("text") or ""),
                "scanSummary": str(control("scanSummary").property("text") or ""),
                **{f"scan_{index}_preview":
                   str(control(f"scanPreview_{index}").property("text") or "")
                   for index in range(scan_count())},
            },
            "frequencyWarning": frequency_warning,
            "scanWarning": scan_warning,
            "summaryWarning": summary_warning,
            "formErrors": form_errors,
            "finalizeEnabled": bool(control("configurationFinalize").isEnabled()),
            "finalizeVisible": bool(control("configurationFinalize").isVisible()),
            "saveEnabled": bool(control("configurationSave").isEnabled()),
            "backEnabled": bool(control("configurationBack").isEnabled()),
            "editable": bool(control("testConfigurationDutGroup").isEnabled()),
            "driver": driver,
            "readOnly": read_only,
            "readOnlyNotice": str(
                control("testConfigurationReadOnlyNotice").property("text") or ""),
            "simulationNotice": str(
                control("testConfigurationSimulationNotice").property("text") or ""),
            "scanCount": scan_count(),
            "runStatus": str(control("runStatusLabel").property("text") or ""),
            "compression": int(control("compressionCombo").property("currentIndex")),
            "attenuator": int(control("attenuatorCombo").property("currentIndex")),
            "fieldTexts": field_texts(),
        }

    def form_focus_order():
        """Tab through the form and keep the page's own ordered control keys."""
        sequence = []
        control("freq_startInput").forceActiveFocus()
        pump(2)
        for _ in range(200):
            item = active_focus()
            key = _item_key(item) if item is not None else "none"
            if _is_form_key(key):
                if sequence and key in (sequence[0], sequence[-1]):
                    # Either the cycle wraps back to the first control or Tab
                    # cannot leave the Quick scene and the last control sticks.
                    return sequence
                sequence.append(key)
            QTest.keyClick(tab_target, Qt.Key.Key_Tab)
            pump(2)
        raise RuntimeError(f"Form focus order did not close: {sequence}")

    def record_state(name):
        # Visibility and text changes re-run the QML layout asynchronously; wait
        # until three successive geometry samples agree before grabbing or
        # comparing, otherwise a state can be measured mid-layout.
        previous = None
        stable = 0
        deadline = monotonic() + 5
        while monotonic() < deadline:
            current = geometry()
            if current == previous:
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
                previous = current
            pump(2)
            QTest.qWait(10)
        else:
            raise RuntimeError(f"{name}: layout did not settle")
        states[name] = {
            "file": grab(name),
            "facts": facts(),
            "rectangles": geometry(),
            "focusOrder": form_focus_order(),
        }

    def set_test_mode(enabled):
        if qml:
            wizard.test.set_test_mode(enabled)
        else:
            page.set_test_mode(enabled)
        pump(10)

    def add_scan_plan():
        if qml:
            wizard.test.scanAction("add", -1)
        else:
            page.add_power_scan_plan()
        pump(10)

    def remove_last_scan_plan():
        if qml:
            wizard.test.scanAction("remove", wizard.test.scanCount - 1)
        else:
            page.remove_power_scan_plan(page.power_scan_plan_rows[-1])
        pump(10)

    def set_frequency_stop(text):
        if qml:
            wizard.test.edit("freq_stop", text)
        else:
            page.freq_stop.setValue(float(text))
        pump(10)

    def set_read_only(reason):
        if qml:
            wizard.test.set_read_only(reason)
        else:
            page.set_read_only(reason)
        pump(10)

    # 1. Default: driver enabled, two configured scan segments.
    record_state("default")

    # 2. No driver: the driver card disappears from both sides.
    driver = wizard.test.driver_mode_requested() if qml else page.driver_mode_requested()
    if not driver:
        raise RuntimeError("Default test-configuration state is not driver-enabled")
    set_test_mode(False)
    record_state("no-driver")
    set_test_mode(True)

    # 3. Multi-segment: one more power scan plan than the fixture ships with.
    configured = scan_count()
    add_scan_plan()
    if scan_count() != configured + 1:
        raise RuntimeError(
            f"Adding a scan plan did not add one row: {configured} -> {scan_count()}")
    record_state("multi-segment")
    remove_last_scan_plan()

    # 4. Invalid input: an off-grid frequency stop keeps the typed value.
    set_frequency_stop(INVALID_FREQUENCY_STOP)
    if not facts()["frequencyWarning"]:
        raise RuntimeError(
            "Off-grid frequency stop did not raise the frequency preview warning")
    record_state("invalid")
    set_frequency_stop(RESTORED_FREQUENCY_STOP)

    # 5. Frozen read-only: the production read-only switch used by the session.
    set_read_only(READ_ONLY_REASON)
    record_state("read-only")

    return {"states": states}


def compare_test_configuration_states(widgets, qml):
    comparisons = {}
    problems = []
    for name, reference in widgets["testConfigurationParity"]["states"].items():
        candidate = qml["testConfigurationParity"]["states"][name]
        for field in ("facts", "focusOrder"):
            if reference[field] != candidate[field]:
                problems.append(
                    f"{name}: {field} differs: {reference[field]} / {candidate[field]}")
        left, right = reference["rectangles"], candidate["rectangles"]
        only_left = sorted(set(left) - set(right))
        only_right = sorted(set(right) - set(left))
        if only_left or only_right:
            problems.append(f"{name}: rectangle keys differ: only Widgets {only_left}; "
                            f"only QML {only_right}")
        common = sorted(set(left) & set(right))
        deltas = {key: [round(b - a, 3) for a, b in zip(left[key], right[key])]
                  for key in common}
        largest = max((abs(delta) for values in deltas.values() for delta in values),
                      default=0)
        over = {key: deltas[key] for key in common
                if max(abs(delta) for delta in deltas[key]) > 2}
        comparisons[name] = {"deltas": deltas, "maximumDelta": largest,
                             "withinTwoPixels": largest <= 2,
                             "onlyWidgets": only_left, "onlyQml": only_right,
                             "widgetsRectangles": reference["rectangles"],
                             "qmlRectangles": candidate["rectangles"]}
        if largest > 2:
            problems.append(
                f"{name}: maximum rectangle delta {largest} exceeds 2 logical pixels: {over}")
            problems.append(
                f"{name}: widgets form={reference['rectangles'].get('form')} "
                f"notice={reference['rectangles'].get('readOnlyNotice')} "
                f"scroll={reference['rectangles'].get('scroll')}")
    if problems:
        raise RuntimeError("Test-configuration parity mismatch: " + " | ".join(problems))
    return comparisons
