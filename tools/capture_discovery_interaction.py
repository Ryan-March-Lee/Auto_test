"""Capture paired discovery-page states and animation keyframes from the production assemblies.

Each frontend runs in its own process against a temporary Mock fixture, on the same
1280x820 logical client area as the phase-0 baseline.  The waiting deck is frozen at the
same elapsed millisecond on both sides: ``ScanWaitStack`` and the QML ``WaitDeckPainted``
read one pure function (``scan_card_scene.wait_poses_at``), so a frozen frame must match.

Run from the repository root with the locked project interpreter::

    & "D:\\Anaconda\\envs\\Auto_test\\python.exe" tools/capture_discovery_interaction.py \
        --output test_results/parity/discovery-interaction
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from presentation.qt.photon_card import PARTICLE_PERIOD_MS as _PARTICLE_PERIOD_MS
from tools.capture_qml_widget_baseline import INTERPRETER, WINDOW_SIZE, _prepare_fixture

#: Frozen deck positions (ms into the 2140 ms cycle): stacked, mid-fan, fully fanned, closing.
DECK_FRAMES = (0, 260, 640, 1300)

#: Frozen "查找设备" card states as (ambient, particle) in 0..1.
PROMPT_FRAMES = ((0.0, 0.0), (0.45, 0.8))


def _child_source(frontend: str, fixture: Path, output: Path) -> str:
    return f'''\
import json
import os
import sys
from pathlib import Path

root_dir = Path({str(PROJECT_ROOT)!r})
sys.path.insert(0, str(root_dir))
fixture = Path({str(fixture)!r})
output = Path({str(output)!r})
frontend = {frontend!r}

os.environ["QT_QUICK_BACKEND"] = "software"

from PySide6.QtCore import QPoint, QPointF, QRect, qVersion
from PySide6.QtGui import QFontInfo
from PySide6.QtTest import QTest
from infrastructure.discovery.instrument_discovery import SCAN_MODE_SIMULATED, build_scanner
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from infrastructure.discovery.simulated_network import demo_idn_responses

paths = PathService(fixture)
registry = InstrumentRegistry.load(paths.instruments_file)

def fixed_scanner_factory(mode):
    if mode != SCAN_MODE_SIMULATED:
        raise RuntimeError("Capture only permits simulated discovery")
    return build_scanner(registry=registry, mode=SCAN_MODE_SIMULATED,
                         responses=demo_idn_responses(registry), timeout_s=0.01)

def empty_scanner_factory(mode):
    from dataclasses import dataclass
    @dataclass
    class Result:
        devices: list
        failures: list
        notices: list
        mode: str
    class Empty:
        def __init__(self):
            self.result = Result([], [], [], SCAN_MODE_SIMULATED)
        def set_cancel_event(self, event):
            pass
        def request_cancel(self):
            pass
        def scan(self, subnet, progress=None):
            return self.result
    return Empty()

if frontend == "widgets":
    from presentation.qt.main_window import MainWindow, build_application
    app = build_application([], paths=paths)
    window = MainWindow(paths=paths)
    window._confirm_exit = lambda: True
    window._apply_page_animations(False)
    window.resize(*{WINDOW_SIZE!r})
    window.show()
    app.processEvents()
    window.connection_page.discovery_panel.scanner_factory = fixed_scanner_factory
    window._enter_test_mode(True)
else:
    from PySide6.QtGui import QGuiApplication
    from presentation.qt.quick.configuration_window import build_configuration_window
    from tests.support.quick_controls import quick_control
    app = QGuiApplication([])
    app.setApplicationName("PA自动测试系统")
    app.setApplicationVersion("1.0")
    app.setOrganizationName("PA Test Lab")
    engine, window, wizard = build_configuration_window(
        paths=paths, scanner_factory=fixed_scanner_factory,
    )
    wizard.motionEnabled = False
    window.resize(*{WINDOW_SIZE!r})
    window.show()
    app.processEvents()
    wizard.start_session(True)

if tuple(window.size().toTuple()) != {WINDOW_SIZE!r}:
    raise RuntimeError(f"Unexpected client size: {{window.size()}}")

def pump(count=20):
    for _ in range(count):
        app.processEvents()

def wait(milliseconds):
    QTest.qWait(milliseconds)
    app.processEvents()

def rect_of(widget, reference):
    point = widget.mapTo(reference, QPoint(0, 0))
    return [point.x(), point.y(), widget.width(), widget.height()]

def scene_of(item):
    p = item.mapToScene(QPointF(0.0, 0.0))
    return [round(p.x(), 1), round(p.y(), 1), round(item.width(), 1), round(item.height(), 1)]

def capture(name, crop=None):
    pump()
    wait(60)
    image = window.grabWindow() if frontend == "qml" else window.grab()
    if image.isNull():
        raise RuntimeError(f"Could not grab {{frontend}} window")
    dpr = image.devicePixelRatio()
    if crop is not None:
        image = image.copy(QRect(*(round(value * dpr) for value in crop)))
    target = output / f"{{frontend}}-{{name}}.png"
    if not image.save(str(target)):
        raise RuntimeError(f"Could not save {{target}}")
    return target.name

# ---- idle -------------------------------------------------------------------
pump(30)
wait(150)
frames = {{}}
geometry = {{}}
if frontend == "widgets":
    page = window.connection_page
    panel = page.discovery_panel
    geometry["idle"] = {{
        "results": rect_of(panel.results_box, window),
        "scanCard": rect_of(panel.scan_btn, window),
        "actions": rect_of(panel.actions_row, window),
        "subnet": rect_of(panel.subnet_edit, window),
        "mode": rect_of(panel.mode_combo, window),
    }}
else:
    host = window
    geometry["idle"] = {{
        "results": scene_of(quick_control(host, "discoveryResultsBox")),
        "scanCard": scene_of(quick_control(host, "discoveryScan")),
        "actions": scene_of(quick_control(host, "discoveryActionsRow")),
        "subnet": scene_of(quick_control(host, "scanSubnetInput")),
        "mode": scene_of(quick_control(host, "scanMode")),
    }}

def _freeze_prompt(ambient: float, particle: float) -> None:
    """把“查找设备”卡片的环境光带 / 粒子冻在同一刻，静态截图才可比。"""
    if frontend == "widgets":
        prompt_card._frame_timer.stop()
        prompt_card._ambient = float(ambient)
        prompt_card._particle = float(particle)
        prompt_card.update()
    else:
        prompt_card.setProperty("motionEnabled", False)
        prompt_card.setProperty("sweepProgress", float(ambient))
        prompt_card.setProperty("particlePhase", float(particle))

# ---- idle -------------------------------------------------------------------
pump(30)
wait(150)
if frontend == "widgets":
    prompt_card = window.connection_page.discovery_panel.scan_btn
else:
    prompt_card = quick_control(window, "discoveryScan")
prompt_box = (scene_of if frontend == "qml" else lambda w: rect_of(w, window))(prompt_card)
prompt_crop = (prompt_box[0] - 12, prompt_box[1] - 12, prompt_box[2] + 24, prompt_box[3] + 24)
geometry["prompt"] = {{"scanCard": prompt_box}}

for ambient, particle in {PROMPT_FRAMES!r}:
    _freeze_prompt(ambient, particle)
    pump(5)
    wait(40)
    frames[f"prompt-{{int(ambient * 100)}}-{{int(particle * 100)}}"] = capture(
        f"prompt-{{int(ambient * 100)}}-{{int(particle * 100)}}", prompt_crop
    )

#: 常驻的“查找设备”卡片用同一个静止帧进入每种页面状态，整页差分才只反映版面。
_freeze_prompt(0.0, 0.0)
pump(5)
wait(60)
frames = {{"idle": capture("idle")}}

# ---- waiting: freeze the deck at the same elapsed millisecond on both sides ----
import threading
release = threading.Event()

def delayed_factory(mode):
    scanner = fixed_scanner_factory(mode)
    real_scan = scanner.scan
    def scan(subnet, progress=None):
        release.wait(8)
        return real_scan(subnet, progress=progress)
    scanner.scan = scan
    return scanner

if frontend == "widgets":
    panel = window.connection_page.discovery_panel
    panel.scanner_factory = delayed_factory
    panel.request_scan()
else:
    wizard.discovery.scanner_factory = delayed_factory
    wizard.discovery.request("scan")
pump(20)
wait(120)

#: The deck stage rectangle (its geometry, not its contents) for the keyframe crop.
if frontend == "widgets":
    deck_item = panel.wait_stack
else:
    deck_item = quick_control(window, "discoveryWaitDeck")
deck_box = (scene_of if frontend == "qml" else lambda w: rect_of(w, window))(deck_item)
deck_crop = (deck_box[0] - 12, deck_box[1] - 12, deck_box[2] + 24, deck_box[3] + 24)
geometry["deck"] = {{"waitStack": deck_box}}

for elapsed in {DECK_FRAMES!r}:
    if frontend == "widgets":
        deck_item._frame_timer.stop()
        deck_item._elapsed = float(elapsed)
        # 粒子与牌堆同一条时间轴：同一个 elapsed 也要给出同一个相位（Widgets 的粒子
        # 相位来自同一个计时器，只改 ``_elapsed`` 不会一起对齐）。
        deck_item._particle = (float(elapsed) / {_PARTICLE_PERIOD_MS!r}) % 1.0
        deck_item.update()
    else:
        deck_item.setProperty("clockRunning", False)
        deck_item.setProperty("elapsed", float(elapsed))
    pump(5)
    wait(40)
    frames[f"deck-{{elapsed}}"] = capture(f"deck-{{elapsed}}", deck_crop)

release.set()
if frontend == "widgets":
    panel.worker.wait(5000)
    pump(30)
    panel.wait_stack.finish_cycle()
    if panel.deal_animation.is_running():
        panel.deal_animation.finish()
else:
    wizard.discovery.worker.wait(5000)
    pump(20)
wait(200)

# ---- results (nothing selected) ---------------------------------------------
states = {{}}
frames["results"] = capture("results")
if frontend == "widgets":
    page = window.connection_page
    panel = page.discovery_panel
    geometry["results"] = {{
        "results": rect_of(panel.results_box, window),
        "actions": rect_of(panel.actions_row, window),
        "selectAll": rect_of(page.select_all_btn, window),
        "next": rect_of(page.next_btn, window),
        "back": rect_of(panel.back_btn, window),
        "cards": [rect_of(card, window) for card in panel.cards()],
    }}
    states["resultsStatusVisible"] = panel.status_label.isVisible()
    states["resultsStatus"] = panel.status_label.text()
else:
    host = window
    keys = [row[0] for row in wizard.discovery._rows]
    geometry["results"] = {{
        "results": scene_of(quick_control(host, "discoveryResultsBox")),
        "actions": scene_of(quick_control(host, "discoveryActionsRow")),
        "selectAll": scene_of(quick_control(host, "discoverySelectAll")),
        "next": scene_of(quick_control(host, "discoveryApply")),
        "back": scene_of(quick_control(host, "discoveryClear")),
        "cards": [scene_of(quick_control(host, "discovered_" + key)) for key in keys],
    }}
    states["resultsStatusVisible"] = wizard.discovery.state["status"].strip() != ""
    states["resultsStatus"] = wizard.discovery.state["status"]

# ---- all selected ------------------------------------------------------------
if frontend == "widgets":
    window.connection_page.request_select_all()
else:
    wizard.discovery.request("all")
wait(1000)
frames["selected"] = capture("selected")
states["selectedCount"] = (sum(card.is_checked() for card in panel.cards())
                           if frontend == "widgets" else len(wizard.discovery.selectedCards))
if frontend == "widgets":
    states["nextEnabled"] = window.connection_page.next_btn.isEnabled()
else:
    states["nextEnabled"] = wizard.discovery.state["selected"]

# ---- back to idle, then an empty scan ----------------------------------------
if frontend == "widgets":
    panel.clear_results()
    panel.scanner_factory = empty_scanner_factory
    panel.request_scan()
    panel.worker.wait(5000)
    pump(30)
    panel.wait_stack.finish_cycle()
else:
    wizard.discovery.clear()
    wizard.discovery.scanner_factory = empty_scanner_factory
    wizard.discovery.request("scan")
    wizard.discovery.worker.wait(5000)
    pump(20)
#: 空结果又会重新显示“查找设备”卡片：同一个静止帧再冻一次，整页差分才只反映版面。
_freeze_prompt(0.0, 0.0)
wait(250)
frames["empty"] = capture("empty")
if frontend == "widgets":
    states["emptyStatus"] = panel.status_label.text()
    states["emptyVisible"] = panel.status_label.isVisible()
    states["emptyCards"] = len(panel.cards())
else:
    states["emptyStatus"] = wizard.discovery.state["status"]
    states["emptyHasResults"] = wizard.discovery.state["hasResults"]
    states["emptyRows"] = wizard.discovery.rowCount()

conditions = {{
    "clientSize": window.size().toTuple(),
    "devicePixelRatio": float(window.devicePixelRatioF() if frontend == "widgets" else window.devicePixelRatio()),
    "logicalDpi": window.screen().logicalDotsPerInch(),
    "font": app.font().toString(),
    "fontFamily": QFontInfo(app.font()).family(),
    "platform": app.platformName(),
    "qt": qVersion(),
}}

print(json.dumps({{"frames": frames, "geometry": geometry, "states": states,
                  "conditions": conditions}}, ensure_ascii=True))

if frontend == "widgets":
    if not window.close():
        raise RuntimeError("Production Widgets window refused to close")
else:
    wizard._close_approved = True
    wizard.close_binding.requestClose()
    wizard._close_approved = False
    wait(50)
    if window.isVisible():
        raise RuntimeError("Production QML window refused to close")
'''


def _run_capture(frontend: str, fixture: Path, output: Path) -> dict:
    script_path = output / f"_{frontend}.py"
    script_path.write_text(_child_source(frontend, fixture, output), encoding="utf-8")
    environment = dict(os.environ)
    environment["QT_QUICK_BACKEND"] = "software"
    environment.pop("QT_QPA_PLATFORM", None)
    conda_bin = INTERPRETER.parent / "Library" / "bin"
    environment["PATH"] = os.pathsep.join(
        [str(INTERPRETER.parent), str(conda_bin), environment.get("PATH", "")]
    )
    try:
        completed = subprocess.run(
            [str(INTERPRETER), str(script_path)],
            cwd=PROJECT_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
    finally:
        script_path.unlink(missing_ok=True)
    if completed.returncode:
        raise RuntimeError(
            f"{frontend} discovery capture failed (exit {completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    records = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not records:
        raise RuntimeError(f"{frontend} discovery capture returned no metadata")
    return json.loads(records[-1])


def _validate(records) -> None:
    widgets, qml = records["widgets"], records["qml"]
    if widgets["conditions"] != qml["conditions"]:
        raise RuntimeError("The two captures used different display conditions")
    for state, expected in widgets["geometry"].items():
        actual = qml["geometry"].get(state)
        if not isinstance(expected, dict) or not isinstance(actual, dict):
            continue
        for name, value in expected.items():
            if not isinstance(value, list) or len(value) != 4:
                continue
            if name == "status" and not widgets["states"].get("resultsStatusVisible", False):
                # 没有提示语时 Widgets 的状态行是隐藏的，矩形只是布局残留值；这里只比对
                # 真的显示出来的状态行（空结果那一段另比矩形与文案）。
                continue
            other = actual.get(name)
            if not isinstance(other, list) or len(other) != 4:
                raise RuntimeError(f"{state}.{name} missing in the QML capture")
            if any(abs(a - b) > 2 for a, b in zip(value, other)):
                raise RuntimeError(f"{state}.{name} exceeds tolerance: {value} / {other}")
    if widgets["states"]["selectedCount"] != qml["states"]["selectedCount"]:
        raise RuntimeError(
            "Selection differs: "
            f"{widgets['states']['selectedCount']} / {qml['states']['selectedCount']}"
        )
    if widgets["states"]["emptyStatus"] != qml["states"]["emptyStatus"]:
        raise RuntimeError(
            "Empty-result message differs: "
            f"{widgets['states']['emptyStatus']!r} / {qml['states']['emptyStatus']!r}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not INTERPRETER.is_file():
        parser.error(f"Required project interpreter is missing: {INTERPRETER}")

    output = args.output.resolve()
    if output.exists():
        parser.error(f"Capture directory already exists: {output}")
    output.mkdir(parents=True)
    records = {}
    try:
        for frontend in ("widgets", "qml"):
            with TemporaryDirectory(prefix="fixture-", dir=output) as directory:
                fixture = Path(directory)
                _prepare_fixture(fixture)
                records[frontend] = _run_capture(frontend, fixture, output)
        _validate(records)
        hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(output.glob("*.png"))
        }
        (output / "metadata.json").write_text(
            json.dumps({"frontends": records, "sha256": hashes}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    print(f"Interaction evidence: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
