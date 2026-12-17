"""Capture production QML discovery-page states and animation keyframes.

H8a 退役 Widgets 仪器配置页面后，脚本只走独立 QML 生产入口
（``build_configuration_window``）记录静止、等待牌堆、发牌/翻牌、排布往返与收牌帧；
Widgets 侧基线按归档提交复现，不再在本脚本重建旧控件。

Each capture runs in a fresh process against a temporary Mock fixture on the same
1280x820 logical client area as the phase-0 baseline.

Run from the repository root with the locked project interpreter::

    & "D:\\Anaconda\\envs\\Auto_test\\python.exe" tools/capture_discovery_interaction.py \
        --output artifacts/parity/discovery-interaction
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

from tools.evidence_paths import output_argument
from tools.capture_qml_widget_baseline import INTERPRETER, WINDOW_SIZE, _prepare_fixture

DECK_FRAMES = (0, 260, 640, 1300)
PROMPT_FRAMES = ((0.0, 0.0), (0.45, 0.8))
TRANSITION_FRAMES = (0, 160, 350, 600)


_CHILD_TEMPLATE = r'''
import json
import os
import sys
from pathlib import Path
from time import monotonic

root_dir = Path(@@PROJECT_ROOT@@)
sys.path.insert(0, str(root_dir))
fixture = Path(@@FIXTURE@@)
output = Path(@@OUTPUT@@)

os.environ["QT_QUICK_BACKEND"] = "software"

from PySide6.QtCore import QEasingCurve, QObject, QPointF, QRect, qVersion
from PySide6.QtGui import QFontInfo
from PySide6.QtTest import QTest
from infrastructure.discovery.instrument_discovery import SCAN_MODE_SIMULATED, build_scanner
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from infrastructure.discovery.simulated_network import demo_idn_responses
from presentation.qt.card_deal_scene import (
    DEAL_FLY_MS,
    DEAL_SETTLE_MS,
    DEAL_STAGGER_MS,
    FLIP_MS,
    FLIP_STAGGER_MS,
    RETURN_FLIP_MS,
    RETURN_FLIP_STAGGER_MS,
    RETURN_FLY_MS,
    RETURN_FLY_STAGGER_MS,
)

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

from PySide6.QtGui import QGuiApplication
from presentation.qt.quick.configuration_window import build_configuration_window
from tests.support.quick_controls import click_quick_control, quick_control

app = QGuiApplication([])
app.setApplicationName("PA自动测试系统")
app.setApplicationVersion("1.0")
app.setOrganizationName("PA Test Lab")
engine, window, wizard = build_configuration_window(
    paths=paths, scanner_factory=fixed_scanner_factory,
)
wizard.motionEnabled = False
window.resize(*@@WINDOW_SIZE@@)
window.show()
app.processEvents()
wizard.start_session(True)

if tuple(window.size().toTuple()) != @@WINDOW_SIZE@@:
    raise RuntimeError(f"Unexpected client size: {window.size()}")

def pump(count=20):
    for _ in range(count):
        app.processEvents()

def wait(milliseconds):
    QTest.qWait(milliseconds)
    app.processEvents()

def scene_of(item):
    p = item.mapToScene(QPointF(0.0, 0.0))
    return [round(p.x(), 1), round(p.y(), 1), round(item.width(), 1), round(item.height(), 1)]

def capture(name):
    pump()
    wait(60)
    image = window.grabWindow()
    if image.isNull():
        raise RuntimeError("Could not grab qml window")
    target = output / f"qml-{name}.png"
    if not image.save(str(target)):
        raise RuntimeError(f"Could not save {target}")
    return target.name

def wait_until(predicate, timeout_ms=6000, step=10):
    deadline = monotonic() + timeout_ms / 1000.0
    while monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        QTest.qWait(step)
    app.processEvents()
    return bool(predicate())

# ---- idle -------------------------------------------------------------------
pump(30)
wait(150)
frames = {}
geometry = {}
geometry["idle"] = {
    "results": scene_of(quick_control(window, "discoveryResultsBox")),
    "scanCard": scene_of(quick_control(window, "discoveryScan")),
    "actions": scene_of(quick_control(window, "discoveryActionsRow")),
    "subnet": scene_of(quick_control(window, "scanSubnetInput")),
    "mode": scene_of(quick_control(window, "scanMode")),
}

def _freeze_prompt(ambient: float, particle: float) -> None:
    prompt_card.setProperty("motionEnabled", False)
    prompt_card.setProperty("sweepProgress", float(ambient))
    prompt_card.setProperty("particlePhase", float(particle))

prompt_card = quick_control(window, "discoveryScan")
geometry["prompt"] = {"scanCard": scene_of(prompt_card)}
for ambient, particle in @@PROMPT_FRAMES@@:
    _freeze_prompt(ambient, particle)
    pump(5)
    wait(40)
    frames[f"prompt-{int(ambient * 100)}-{int(particle * 100)}"] = capture(
        f"prompt-{int(ambient * 100)}-{int(particle * 100)}"
    )
_freeze_prompt(0.0, 0.0)
pump(5)
wait(60)
frames["idle"] = capture("idle")

# ---- waiting: freeze the deck at fixed elapsed positions --------------------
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

wizard.discovery.scanner_factory = delayed_factory
wizard.discovery.request("scan")
pump(20)
wait(120)
deck_item = quick_control(window, "discoveryWaitDeck")
geometry["deck"] = {"waitStack": scene_of(deck_item)}
for elapsed in @@DECK_FRAMES@@:
    deck_item.setProperty("clockRunning", False)
    deck_item.setProperty("elapsed", float(elapsed))
    pump(5)
    wait(40)
    frames[f"deck-{elapsed}"] = capture(f"deck-{elapsed}")

# QML 发牌/翻牌只在动效开启时播放；跑完整时间轴才能取关键帧。
wizard.motionEnabled = True
release.set()
pump(20)
frames = {"idle": frames["idle"], **frames}

# ---- deal / flip ------------------------------------------------------------
wizard.discovery.worker.wait(5000)
pump(20)
wizard.discovery.waitCycleFinished()
deal = quick_control(window, "discoveryDeal")
if not wait_until(lambda: deal.property("running")):
    raise RuntimeError("QML deal animation did not start")
deal.freeze(0.0)

deal_count = wizard.discovery.rowCount()
deal_end = (deal_count - 1) * DEAL_STAGGER_MS + DEAL_FLY_MS
flip_start = deal_end + DEAL_SETTLE_MS
flip_end = flip_start + (deal_count - 1) * FLIP_STAGGER_MS + FLIP_MS
DEAL_FRAMES = (0, deal_end // 3, 2 * deal_end // 3, deal_end)
FLIP_FRAMES = (flip_start + 60, flip_start + FLIP_MS,
               flip_start + 3 * FLIP_STAGGER_MS + 20)
motion = {}

for elapsed in DEAL_FRAMES:
    deal.freeze(float(elapsed))
    frames[f"deal-{elapsed:03d}"] = capture(f"deal-{elapsed:03d}")
for elapsed in FLIP_FRAMES:
    deal.freeze(float(elapsed))
    frames[f"flip-{elapsed:03d}"] = capture(f"flip-{elapsed:03d}")
deal.finishNow()
pump(20)
wizard.motionEnabled = False
pump(20)
wait(200)
motion["deal"] = {
    "cards": deal_count, "flyMs": DEAL_FLY_MS, "staggerMs": DEAL_STAGGER_MS,
    "settleMs": DEAL_SETTLE_MS, "flipMs": FLIP_MS,
    "flipStaggerMs": FLIP_STAGGER_MS, "totalMs": flip_end,
    "framesMs": [*DEAL_FRAMES, *FLIP_FRAMES],
}

# ---- results / selected -----------------------------------------------------
states = {}
frames["results"] = capture("results")
keys = [row[0] for row in wizard.discovery._rows]
geometry["results"] = {
    "results": scene_of(quick_control(window, "discoveryResultsBox")),
    "actions": scene_of(quick_control(window, "discoveryActionsRow")),
    "selectAll": scene_of(quick_control(window, "discoverySelectAll")),
    "next": scene_of(quick_control(window, "discoveryApply")),
    "back": scene_of(quick_control(window, "discoveryClear")),
    "cards": [scene_of(quick_control(window, "discovered_" + key)) for key in keys],
}
states["resultsStatusVisible"] = wizard.discovery.state["status"].strip() != ""
states["resultsStatus"] = wizard.discovery.state["status"]

wizard.discovery.request("all")
wait(1000)
frames["selected"] = capture("selected")
states["selectedCount"] = len(wizard.discovery.selectedCards)
states["nextEnabled"] = wizard.discovery.state["selected"]

# ---- discovery <-> rack roundtrip ------------------------------------------
def transition_frames(prefix, duration, set_progress):
    for ms in @@TRANSITION_FRAMES@@:
        set_progress(ms, easing.valueForProgress(ms / duration))
        pump(5)
        frames[f"{prefix}-{ms:03d}"] = capture(f"{prefix}-{ms:03d}")

easing = QEasingCurve(QEasingCurve.Type.OutCubic)
overlay = quick_control(window, "wizardCardTransition")
apply_pill = quick_control(window, "discoveryApply")
clock = overlay.findChild(QObject, "wizardCardFlightClock")
if clock is None:
    raise RuntimeError("QML wizard card flight clock is missing")
wizard.motionEnabled = True
click_quick_control(window, "discoveryApply")
if not wait_until(lambda: overlay.property("running")):
    raise RuntimeError("QML rack entry transition did not start")
if not clock.setProperty("paused", True):
    raise RuntimeError("Cannot pause the QML rack flight clock")
entry_duration = int(overlay.property("moveDuration"))
transition_frames("to-rack", entry_duration,
                  lambda ms, progress: overlay.setProperty("progress", progress))
wizard.motionEnabled = False
if not wait_until(lambda: wizard.page == "rack" and not overlay.property("running")):
    raise RuntimeError("QML rack entry transition did not settle")
frames["to-rack-end"] = capture("to-rack-end")

wizard.motionEnabled = True
click_quick_control(window, "rackBack")
if not wait_until(lambda: overlay.property("running")):
    raise RuntimeError("QML rack return transition did not start")
if not clock.setProperty("paused", True):
    raise RuntimeError("Cannot pause the QML rack return clock")
return_duration = int(overlay.property("moveDuration"))
transition_frames("from-rack", return_duration,
                  lambda ms, progress: overlay.setProperty("progress", progress))
wizard.motionEnabled = False
if not wait_until(lambda: wizard.page == "discovery" and not overlay.property("running")):
    raise RuntimeError("QML rack return did not settle on discovery")
if not wait_until(lambda: float(apply_pill.property("fill")) >= 0.999, 3000):
    raise RuntimeError("QML next button fill animation did not settle")
pump(10)
frames["from-rack-end"] = capture("from-rack-end")
states["afterReturnPage"] = wizard.page
states["afterReturnRows"] = wizard.discovery.rowCount()
states["afterReturnInteractive"] = wizard.discovery.phase().value == "interactive"
states["afterReturnDealRunning"] = bool(deal.property("running"))
motion["roundtrip"] = {
    "transitionMs": entry_duration,
    "returnMs": return_duration,
    "framesMs": list(@@TRANSITION_FRAMES@@),
}

# ---- return (收牌) ----------------------------------------------------------
_freeze_prompt(0.0, 0.0)
pump(5)
wait(60)
wizard.motionEnabled = True
click_quick_control(window, "discoveryClear")
if not wait_until(lambda: deal.property("running")):
    raise RuntimeError("QML return animation did not start")
deal.freeze(0.0)

return_count = deal_count
return_flip_end = (return_count - 1) * RETURN_FLIP_STAGGER_MS + RETURN_FLIP_MS
return_total = return_flip_end + (return_count - 1) * RETURN_FLY_STAGGER_MS + RETURN_FLY_MS
RETURN_FRAMES = (0, return_flip_end // 2, return_flip_end,
                 return_flip_end + 2 * RETURN_FLY_STAGGER_MS + RETURN_FLY_MS // 2)
for elapsed in RETURN_FRAMES:
    deal.freeze(float(elapsed))
    frames[f"return-{elapsed:03d}"] = capture(f"return-{elapsed:03d}")
deal.finishNow()
pump(20)
wizard.motionEnabled = False
pump(20)
wait(120)
_freeze_prompt(0.0, 0.0)
pump(5)
wait(60)
frames["return-end"] = capture("return-end")
motion["return"] = {
    "cards": return_count, "flipMs": RETURN_FLIP_MS,
    "flipStaggerMs": RETURN_FLIP_STAGGER_MS, "flyMs": RETURN_FLY_MS,
    "flyStaggerMs": RETURN_FLY_STAGGER_MS, "flipEndMs": return_flip_end,
    "totalMs": return_total, "framesMs": list(RETURN_FRAMES),
}

# ---- back to idle, then an empty scan --------------------------------------
wizard.discovery.clear()
wizard.discovery.scanner_factory = empty_scanner_factory
wizard.discovery.request("scan")
wizard.discovery.worker.wait(5000)
pump(20)
_freeze_prompt(0.0, 0.0)
wait(250)
frames["empty"] = capture("empty")
states["emptyStatus"] = wizard.discovery.state["status"]
states["emptyHasResults"] = wizard.discovery.state["hasResults"]
states["emptyRows"] = wizard.discovery.rowCount()

# ---- 动效关闭行为 -----------------------------------------------------------
states["motionSwitchAvailable"] = True
wizard.motionEnabled = False
pump(20)
wizard.discovery.scanner_factory = fixed_scanner_factory
wizard.discovery.request("scan")
wizard.discovery.worker.wait(5000)
pump(60)
wait(150)
states["motionOffDealStarted"] = bool(deal.property("running"))
states["motionOffInteractive"] = wizard.discovery.phase().value == "interactive"
states["motionOffRows"] = wizard.discovery.rowCount()
click_quick_control(window, "discoveryClear")
pump(60)
wait(100)
states["motionOffClearRunning"] = bool(deal.property("running"))
states["motionOffClearRows"] = wizard.discovery.rowCount()

conditions = {
    "clientSize": window.size().toTuple(),
    "devicePixelRatio": float(window.devicePixelRatio()),
    "logicalDpi": window.screen().logicalDotsPerInch(),
    "font": app.font().toString(),
    "fontFamily": QFontInfo(app.font()).family(),
    "platform": app.platformName(),
    "qt": qVersion(),
}

print(json.dumps({"frames": frames, "geometry": geometry, "states": states,
                  "motion": motion, "conditions": conditions}, ensure_ascii=True))

wizard._close_approved = True
wizard.close_binding.requestClose()
wizard._close_approved = False
wait(50)
if window.isVisible():
    raise RuntimeError("Production QML window refused to close")
'''


def _child_source(fixture: Path, output: Path) -> str:
    replacements = {
        "@@PROJECT_ROOT@@": repr(str(PROJECT_ROOT)),
        "@@FIXTURE@@": repr(str(fixture)),
        "@@OUTPUT@@": repr(str(output)),
        "@@WINDOW_SIZE@@": repr(WINDOW_SIZE),
        "@@DECK_FRAMES@@": repr(DECK_FRAMES),
        "@@PROMPT_FRAMES@@": repr(PROMPT_FRAMES),
        "@@TRANSITION_FRAMES@@": repr(TRANSITION_FRAMES),
    }
    source = _CHILD_TEMPLATE
    for token, value in replacements.items():
        source = source.replace(token, value)
    return source


def _run_capture(fixture: Path, output: Path) -> dict:
    script_path = output / "_qml.py"
    script_path.write_text(_child_source(fixture, output), encoding="utf-8")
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
            f"qml discovery capture failed (exit {completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    records = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not records:
        raise RuntimeError("qml discovery capture returned no metadata")
    return json.loads(records[-1])


def _validate(records) -> None:
    qml = records["qml"]
    if not qml.get("frames") or not qml.get("motion"):
        raise RuntimeError("QML discovery capture is missing frames or motion metadata")
    for state, fields in qml["geometry"].items():
        for name, value in fields.items():
            if isinstance(value, list) and len(value) == 4 and (
                value[2] <= 0 or value[3] <= 0
            ):
                raise RuntimeError(f"Invalid QML geometry for {state}.{name}: {value}")
    states = qml["states"]
    for key in ("afterReturnPage", "afterReturnRows", "afterReturnInteractive",
                "afterReturnDealRunning"):
        if key not in states:
            raise RuntimeError(f"Missing QML state {key}")
    if states["afterReturnPage"] != "discovery":
        raise RuntimeError(f"QML rack return did not land on discovery: {states['afterReturnPage']}")
    if not states["afterReturnInteractive"] or states["afterReturnDealRunning"]:
        raise RuntimeError("QML discovery did not return to a settled interactive result")
    if states["selectedCount"] <= 0:
        raise RuntimeError("QML discovery selected no fixture devices")
    if states.get("motionSwitchAvailable") is not True:
        raise RuntimeError("The QML discovery entry is expected to expose the motion switch")
    if states.get("motionOffDealStarted"):
        raise RuntimeError("QML played a deal while motion was disabled")
    if states.get("motionOffClearRunning"):
        raise RuntimeError("QML played a return animation while motion was disabled")
    if states.get("motionOffInteractive") is not True:
        raise RuntimeError("QML did not land directly on the interactive result with motion off")
    if states.get("motionOffClearRows") != 0:
        raise RuntimeError("QML did not clear its rows immediately with motion off")
    if states.get("motionOffRows") != states.get("afterReturnRows"):
        raise RuntimeError(
            "The motion-off scan produced an unexpected card count: "
            f"{states.get('motionOffRows')!r}"
        )
    motion = qml["motion"]
    if motion["deal"]["cards"] != states["afterReturnRows"]:
        raise RuntimeError("QML deal card count does not match the result rows")
    if motion["return"]["cards"] != motion["deal"]["cards"]:
        raise RuntimeError("QML return card count does not match the deal card count")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=output_argument, required=True)
    args = parser.parse_args(argv)
    if not INTERPRETER.is_file():
        parser.error(f"Required project interpreter is missing: {INTERPRETER}")

    output = args.output.resolve()
    if output.exists():
        parser.error(f"Capture directory already exists: {output}")
    output.mkdir(parents=True)
    records = {}
    try:
        with TemporaryDirectory(prefix="fixture-", dir=output) as directory:
            fixture = Path(directory)
            _prepare_fixture(fixture)
            records["qml"] = _run_capture(fixture, output)
        _validate(records)
        hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(output.glob("*.png"))
        }
        (output / "metadata.json").write_text(
            json.dumps({"frontends": records, "sha256": hashes},
                       indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    print(f"Interaction evidence: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
