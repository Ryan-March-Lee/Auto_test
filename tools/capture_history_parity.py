"""Capture the production history page in its four phase-1 states.

The phase-1 history sign-off needs paired Widgets/QML screenshots, critical
rectangles and four business states (empty, loaded, busy, report missing).

Both production entries render the same ``HistoryActions.qml`` controls and the
same ``PlotFrame`` plot surface.  The hybrid Widgets window hosts them in
``QuickHost``/``QuickPlotWidget`` widgets while the independent window loads
them directly, so geometry is read from the Quick scene on both sides with the
hybrid host offset translated into native-window coordinates.

The module is imported by the child process that
``tools/capture_qml_widget_baseline.py`` builds.
"""

import json
import threading
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from PySide6.QtCore import QPoint, QRectF
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFrame

from tests.support.quick_controls import quick_control

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOCK_AMPLIFIER_RESULT = (
    PROJECT_ROOT / "mock_data" / "amplifier" / "20261117T070237Z_7b3d9f21.json"
)
RESULT_IDS = ("20261201T023200Z_a1b2c3d4", "20261201T023200Z_b2c3d4e5")

RECT_KEYS = (
    "left", "leftSurface", "resultsSurface",
    "loadHistory", "openReport", "saveAs",
    "previousFrequency", "frequencyLabel", "nextFrequency",
    "plotZoomOut", "plotZoomIn", "plotZoomReset", "plotViewport",
)

TOLERANCE = 2

#: QML-only facts kept for records but not part of the paired rectangle gate.
QML_ONLY_KEYS = frozenset({"loadedName"})

#: The ready-report hint is a tooltip on Widgets and page text on QML, so only the
#: loaded state exempts it; the busy and missing hints are compared as facts.
REPORT_HINT_EXEMPT_STATES = frozenset({"loaded"})


def _stage_result_directories(query):
    roots = []
    paths = getattr(query, "paths", None)
    if paths is None:
        raise RuntimeError("History query does not expose its PathService")
    roots.append(paths.test_results_dir)
    simulation = getattr(paths, "simulation_paths", None)
    if simulation is not None:
        roots.append(simulation.test_results_dir)
    return tuple(directory / "amplifier" for directory in roots)


def prepare_history_results(query):
    """Write two amplifier stage results; only the first has an archived report."""
    document = json.loads(MOCK_AMPLIFIER_RESULT.read_text(encoding="utf-8"))
    for directory in _stage_result_directories(query):
        directory.mkdir(parents=True, exist_ok=True)
        for identity in RESULT_IDS:
            payload = dict(document)
            payload["measurement_id"] = identity
            (directory / f"{identity}.json").write_text(
                json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        (directory / f"{RESULT_IDS[0]}_report.html").write_text(
            "<html>report</html>", encoding="utf-8"
        )


def capture_history_states(frontend, window, wizard, output, pump,
                           run_discovery, continue_from_discovery):
    """Record the four history states and compare them across both entries."""
    qml = frontend == "qml"
    page = None if qml else window.visualization_page
    session = wizard.workspace.history if qml else None
    query = session.history.query if qml else page.history.query

    states = {}

    def native_rect(widget):
        return [round(value, 3) for value in
                QRectF(widget.mapTo(window, QPoint()), widget.size()).getRect()]

    def host_item_rect(host, name):
        item = quick_control(host, name)
        bounds = item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        bounds.translate(host.mapTo(window, QPoint(0, 0)))
        return [round(value, 3) for value in bounds.getRect()]

    def scene_rect(name):
        item = quick_control(window, name)
        bounds = item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        return [round(value, 3) for value in bounds.getRect()]

    def try_scene_rect(name):
        item = quick_control(window, name)
        if item.width() <= 0 or item.height() <= 0:
            # 空态的文件名行不可见且宽度为 0，不写占位矩形。
            return None
        return scene_rect(name)

    def displayed_text(name):
        if qml:
            return str(quick_control(window, name).property("text") or "")
        return str(quick_control(page.quick_actions, name).property("text") or "")

    def enabled(name):
        item = quick_control(window, name) if qml else quick_control(page.quick_actions, name)
        return bool(item.isEnabled())

    def geometry():
        if qml:
            aliases = {
                "left": "historyLeftPanel",
                "leftSurface": "historyLeftSurface",
                "resultsSurface": "historyResultsSurface",
            }
            values = {key: scene_rect(aliases.get(key, key)) for key in RECT_KEYS}
            if session.loadedName:
                values["frequencyStrip"] = scene_rect("historyFrequencyStrip")
            values["loadedName"] = try_scene_rect("historyLoadedName")
        else:
            surfaces = {
                child.objectName(): child for child in page.findChildren(QFrame)
            }
            values = {
                "left": native_rect(page.control_panel),
                "leftSurface": native_rect(surfaces["measurementSurface"]),
                "resultsSurface": native_rect(surfaces["measurementResultSurface"]),
                "plotViewport": host_item_rect(page.data_plot_widget, "plotViewport"),
            }
            if page.frequency_filmstrip.isVisible():
                values["frequencyStrip"] = native_rect(page.frequency_filmstrip)
            for item_name in ("loadHistory", "openReport", "saveAs",
                              "previousFrequency", "frequencyLabel", "nextFrequency"):
                values[item_name] = host_item_rect(page.quick_actions, item_name)
            for item_name in ("plotZoomOut", "plotZoomIn", "plotZoomReset"):
                values[item_name] = host_item_rect(page.data_plot_widget, item_name)
        return {key: value for key, value in values.items() if value is not None}

    def facts():
        if qml:
            return {
                "loaded": session.loadedName,
                "frequency": displayed_text("frequencyLabel"),
                "reportAvailable": bool(session.reportAvailable),
                "reportHint": session.reportHint,
                "loadEnabled": enabled("loadHistory"),
                "openEnabled": enabled("openReport"),
                "saveEnabled": enabled("saveAs"),
                "previousEnabled": enabled("previousFrequency"),
                "nextEnabled": enabled("nextFrequency"),
                "busy": bool(session.busy),
            }
        return {
            "loaded": page.loaded_filename,
            "frequency": displayed_text("frequencyLabel"),
            "reportAvailable": bool(page._report_available),
            "reportHint": page.open_report_button.toolTip(),
            "loadEnabled": enabled("loadHistory"),
            "openEnabled": enabled("openReport"),
            "saveEnabled": enabled("saveAs"),
            "previousEnabled": enabled("previousFrequency"),
            "nextEnabled": enabled("nextFrequency"),
            "busy": bool(page.busy),
        }

    def grab(name):
        QTest.qWait(70)
        pump(5)
        path = output / f"history-{name}-{frontend}.png"
        image = window.grabWindow() if qml else window.grab()
        if image.isNull() or not image.save(str(path)):
            raise RuntimeError(f"Could not save {path}")
        return path.name

    def wait_until(predicate, deadline=8):
        end = monotonic() + deadline
        while monotonic() < end:
            pump(5)
            if predicate():
                return True
            QTest.qWait(20)
        return False

    def wait_idle():
        stable = 0
        end = monotonic() + 8
        while monotonic() < end:
            pump(5)
            busy = session.busy if qml else page.busy
            stable = stable + 1 if not busy else 0
            if stable >= 4:
                return True
            QTest.qWait(40)
        return False

    def record(name):
        states[name] = {"file": grab(name), "facts": facts(), "rectangles": geometry()}

    def load_result(identity):
        if not wait_idle():
            raise RuntimeError("History page never became idle before load")
        if qml:
            session.openPicker()
            if not wait_until(lambda: session.pickerOpen):
                raise RuntimeError("QML history picker did not open")
            if not wait_until(lambda: not session.busy and len(session.rows) >= 2):
                raise RuntimeError("QML history picker rows did not arrive")
            index = next(
                (position for position, row in enumerate(session.rows)
                 if row["filename"] == f"{identity}.json"), None)
            if index is None:
                raise RuntimeError(f"{identity} is missing from the picker rows")
            session.select(index)
            if not session.hasSelection:
                raise RuntimeError("QML history picker selection failed")
            session.loadSelected()
            if not wait_until(lambda: session.loadedName == f"{identity}.json"):
                raise RuntimeError(f"QML did not load {identity}")
        else:
            loaded = query.load(f"stage::amplifier::{identity}")
            page.chooser = lambda: loaded
            if not page.load_test_data():
                raise RuntimeError(f"Widgets did not load {identity}")
        if not wait_idle():
            raise RuntimeError(f"History page stayed busy after loading {identity}")
        pump(10)
        expected = f"{identity}.json"
        current = session.loadedName if qml else page.loaded_filename
        if current != expected:
            raise RuntimeError(f"Loaded result mismatch: {current} != {expected}")

    # 1. Empty: no archived result loaded.
    record("empty")

    prepare_history_results(query)

    # 2. Loaded: an amplifier result whose archived report exists.
    load_result(RESULT_IDS[0])
    record("loaded")

    # 3. Busy: a report lookup held open while the page is captured.
    service = session._reports if qml else page.run_history_service
    release = threading.Event()
    original = service.report_for_result

    def blocked(result_id):
        release.wait(5)
        return original(result_id)

    with patch.object(service, "report_for_result", blocked):
        if qml:
            session.refresh_report()
        else:
            page._refresh_report_button()
        if not wait_until(lambda: (session.busy if qml else page.busy), deadline=5):
            release.set()
            raise RuntimeError("History page did not enter the busy state")
        record("busy")
        release.set()
    if not wait_idle():
        raise RuntimeError("History page stayed busy after the report lookup")

    # 4. Report missing: an amplifier result without an archived report.
    load_result(RESULT_IDS[1])
    record("missing")

    return {"states": states}


def compare_history_states(widgets, qml):
    comparisons = {}
    problems = []
    for name, reference in widgets["historyParity"]["states"].items():
        candidate = qml["historyParity"]["states"][name]
        left_facts, right_facts = reference["facts"], candidate["facts"]
        # The ready-report hint wording intentionally differs (QML "打开归档报告" vs
        # Widgets tooltip); the busy and report-missing hints are still compared.
        exempt = (
            {"reportHint"} if name in REPORT_HINT_EXEMPT_STATES else frozenset()
        )
        compared_facts = {
            key: value for key, value in left_facts.items() if key not in exempt
        }
        compared_candidate = {
            key: value for key, value in right_facts.items() if key not in exempt
        }
        if compared_facts != compared_candidate:
            problems.append(
                f"{name}: facts differ: {compared_facts} / {compared_candidate}")
        left, right = reference["rectangles"], candidate["rectangles"]
        only_left = sorted(set(left) - set(right) - QML_ONLY_KEYS)
        only_right = sorted(set(right) - set(left) - QML_ONLY_KEYS)
        if only_left or only_right:
            problems.append(
                f"{name}: rectangle keys differ: only Widgets {only_left}; "
                f"only QML {only_right}")
        common = sorted(set(left) & set(right))
        deltas = {
            key: [round(b - a, 3) for a, b in zip(left[key], right[key])]
            for key in common
        }
        largest = max(
            (abs(delta) for values in deltas.values() for delta in values), default=0)
        over = {key: deltas[key] for key in common
                if max(abs(delta) for delta in deltas[key]) > TOLERANCE}
        comparisons[name] = {
            "deltas": deltas,
            "maximumDelta": largest,
            "withinTwoPixels": largest <= TOLERANCE,
            "onlyWidgets": only_left,
            "onlyQml": only_right,
            "widgetsRectangles": left,
            "qmlRectangles": right,
        }
        if largest > TOLERANCE:
            problems.append(
                f"{name}: maximum rectangle delta {largest} exceeds "
                f"{TOLERANCE} logical pixels: {over}")
    if problems:
        raise RuntimeError("History parity mismatch: " + " | ".join(problems))
    return comparisons
