"""Capture the production QML history page in its four phase-1 states.

历史页的 phase-1 签收原来需要 Widgets/QML 成对截图、关键矩形与四个业务状态
（empty、loaded、busy、report missing）。Widgets 历史结果页已在 H6 退役，当前
模块只走独立 QML 生产入口；Widgets 侧历史基线按归档提交复现。QML 仍渲染共享
``HistoryActions.qml`` 控件与 ``PlotFrame`` 曲线面，几何从 Quick 场景读取。
"""

import json
import threading
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from PySide6.QtCore import QRectF
from PySide6.QtTest import QTest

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
    """Record the four QML history states; Widgets baseline is archived before H6."""
    if frontend != "qml" or wizard is None:
        raise RuntimeError("Widgets 历史结果页已在 H6 退役；历史 Widgets 基线请按归档提交复现")
    session = wizard.workspace.history
    query = session.history.query

    states = {}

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
        return str(quick_control(window, name).property("text") or "")

    def enabled(name):
        return bool(quick_control(window, name).isEnabled())

    def geometry():
        aliases = {
            "left": "historyLeftPanel",
            "leftSurface": "historyLeftSurface",
            "resultsSurface": "historyResultsSurface",
        }
        values = {key: scene_rect(aliases.get(key, key)) for key in RECT_KEYS}
        if session.loadedName:
            values["frequencyStrip"] = scene_rect("historyFrequencyStrip")
        values["loadedName"] = try_scene_rect("historyLoadedName")
        return {key: value for key, value in values.items() if value is not None}

    def facts():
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

    def grab(name):
        QTest.qWait(70)
        pump(5)
        path = output / f"history-{name}-{frontend}.png"
        image = window.grabWindow()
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
            busy = session.busy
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
        if not wait_idle():
            raise RuntimeError(f"History page stayed busy after loading {identity}")
        pump(10)
        expected = f"{identity}.json"
        current = session.loadedName
        if current != expected:
            raise RuntimeError(f"Loaded result mismatch: {current} != {expected}")

    # 1. Empty: no archived result loaded.
    record("empty")

    prepare_history_results(query)

    # 2. Loaded: an amplifier result whose archived report exists.
    load_result(RESULT_IDS[0])
    record("loaded")

    # 3. Busy: a report lookup held open while the page is captured.
    service = session._reports
    release = threading.Event()
    original = service.report_for_result

    def blocked(result_id):
        release.wait(5)
        return original(result_id)

    with patch.object(service, "report_for_result", blocked):
        session.refresh_report()
        if not wait_until(lambda: session.busy, deadline=5):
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
