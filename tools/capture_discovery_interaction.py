"""Capture paired discovery-page states and animation keyframes from the production assemblies.

The QML side runs the independent Qt Quick production entry
(``build_configuration_window``); the Widgets baseline side uses the internal
``MainWindow`` baseline factory retained for baseline review/archived-commit
reproduction.  ``launcher.py --widgets`` is retired and is not used here.

Each frontend runs in its own process against a temporary Mock fixture, on the same
1280x820 logical client area as the phase-0 baseline.  The waiting deck is frozen at the
same elapsed millisecond on both sides: ``ScanWaitStack`` and the QML ``WaitDeckPainted``
read one pure function (``scan_card_scene.wait_poses_at``), so a frozen frame must match.
The deal / flip and return timelines are frozen the same way: Widgets
``CardDealAnimation`` and QML ``CardDealPainted`` both build a
``card_deal_scene.DealScene`` from the same ``elapsed`` milliseconds, and the
discovery <-> rack round trip freezes both hosts' 700 ms card-flight clocks at the same
sample times.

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
from presentation.qt.photon_card import PARTICLE_PERIOD_MS as _PARTICLE_PERIOD_MS
from tools.capture_qml_widget_baseline import INTERPRETER, WINDOW_SIZE, _prepare_fixture

#: Frozen deck positions (ms into the 2140 ms cycle): stacked, mid-fan, fully fanned, closing.
DECK_FRAMES = (0, 260, 640, 1300)

#: Frozen "查找设备" card states as (ambient, particle) in 0..1.
PROMPT_FRAMES = ((0.0, 0.0), (0.45, 0.8))

#: Frozen discovery <-> rack card-flight samples (ms into the 700 ms transition).
TRANSITION_FRAMES = (0, 160, 350, 600)


def _child_source(frontend: str, fixture: Path, output: Path) -> str:
    return f'''\
import json
import os
import sys
from pathlib import Path
from time import monotonic

root_dir = Path({str(PROJECT_ROOT)!r})
sys.path.insert(0, str(root_dir))
fixture = Path({str(fixture)!r})
output = Path({str(output)!r})
frontend = {frontend!r}

os.environ["QT_QUICK_BACKEND"] = "software"

from PySide6.QtCore import QEasingCurve, QObject, QPoint, QPointF, QRect, qVersion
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
    from tests.support.quick_controls import click_quick_control, quick_control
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

if frontend == "qml":
    #: QML 的发牌/翻牌只在动效开启时播放；跑完整时间轴才能与 Widgets 对照。
    wizard.motionEnabled = True
release.set()

def wait_until(predicate, timeout_ms=6000, step=10):
    deadline = monotonic() + timeout_ms / 1000.0
    while monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        QTest.qWait(step)
    app.processEvents()
    return bool(predicate())

# ---- deal / flip: freeze the shared DealScene at the same elapsed on both sides ----
if frontend == "widgets":
    panel.worker.wait(5000)
    pump(30)
    panel.wait_stack.finish_cycle()
    deal = panel.deal_animation
    if not deal.is_running():
        raise RuntimeError("Widgets deal animation did not start")
    deal._timer.stop()
else:
    wizard.discovery.worker.wait(5000)
    pump(20)
    wizard.discovery.waitCycleFinished()
    deal = quick_control(window, "discoveryDeal")
    if not wait_until(lambda: deal.property("running")):
        raise RuntimeError("QML deal animation did not start")
    deal.freeze(0.0)

deal_count = len(panel.cards()) if frontend == "widgets" else wizard.discovery.rowCount()
deal_end = (deal_count - 1) * DEAL_STAGGER_MS + DEAL_FLY_MS
flip_start = deal_end + DEAL_SETTLE_MS
flip_end = flip_start + (deal_count - 1) * FLIP_STAGGER_MS + FLIP_MS
DEAL_FRAMES = (0, deal_end // 3, 2 * deal_end // 3, deal_end)
FLIP_FRAMES = (flip_start + 60, flip_start + FLIP_MS,
               flip_start + 3 * FLIP_STAGGER_MS + 20)
motion = {{}}

def freeze_deal(elapsed_ms):
    if frontend == "widgets":
        deal._timer.stop()
        deal._elapsed = float(elapsed_ms)
        deal.update()
    else:
        deal.freeze(float(elapsed_ms))

for elapsed in DEAL_FRAMES:
    freeze_deal(elapsed)
    frames[f"deal-{{elapsed:03d}}"] = capture(f"deal-{{elapsed:03d}}")
for elapsed in FLIP_FRAMES:
    freeze_deal(elapsed)
    frames[f"flip-{{elapsed:03d}}"] = capture(f"flip-{{elapsed:03d}}")

if frontend == "widgets":
    deal.finish()
else:
    deal.finishNow()
pump(20)
if frontend == "qml":
    #: 静态结果帧沿用旧归档条件（动效关闭态）；关闭后悬浮开关文本与整页状态同一。
    wizard.motionEnabled = False
    pump(20)
wait(200)
motion["deal"] = {{
    "cards": deal_count, "flyMs": DEAL_FLY_MS, "staggerMs": DEAL_STAGGER_MS,
    "settleMs": DEAL_SETTLE_MS, "flipMs": FLIP_MS,
    "flipStaggerMs": FLIP_STAGGER_MS, "totalMs": flip_end,
    "framesMs": [*DEAL_FRAMES, *FLIP_FRAMES],
}}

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

# ---- discovery <-> rack roundtrip: shared card flight frozen at the same elapsed ----
easing = QEasingCurve(QEasingCurve.Type.OutCubic)

def transition_frames(prefix, duration, set_progress):
    for ms in {TRANSITION_FRAMES!r}:
        set_progress(ms, easing.valueForProgress(ms / duration))
        pump(5)
        frames[f"{{prefix}}-{{ms:03d}}"] = capture(f"{{prefix}}-{{ms:03d}}")

if frontend == "widgets":
    rack = window.rack_page
    window.connection_page.request_next()
    if window.view_stack.currentWidget() is not rack or not rack.transition_running():
        raise RuntimeError("Widgets rack entry transition did not start")
    animation = rack.board._animation
    entry_duration = int(animation.duration())
    animation.pause()
    transition_frames("to-rack", entry_duration,
                      lambda ms, _progress: animation.setCurrentTime(ms))
    rack.finish_transition()
    pump(10)
    frames["to-rack-end"] = capture("to-rack-end")

    rack.back_btn.click()
    if not rack.transition_running():
        raise RuntimeError("Widgets rack return transition did not start")
    animation = rack.board._animation
    return_duration = int(animation.duration())
    animation.pause()
    transition_frames("from-rack", return_duration,
                      lambda ms, _progress: animation.setCurrentTime(ms))
    rack.finish_transition()
    if not wait_until(lambda: window.view_stack.currentWidget() is window.connection_page):
        raise RuntimeError("Widgets rack return did not settle on discovery")
    #: 回到发现页时“下一步”胶囊从灰白重播一遍填充（``showEvent`` 重新起动画）；
    #: 等它走完再取终态帧，否则拍到半块蓝色，两次运行还会停在不同的中间进度。
    if not wait_until(lambda: window.connection_page.next_btn._fill >= 0.999, 3000):
        raise RuntimeError("Widgets next button fill animation did not settle")
    pump(10)
    frames["from-rack-end"] = capture("from-rack-end")
    states["afterReturnPage"] = "discovery"
    states["afterReturnRows"] = len(panel.cards())
    states["afterReturnInteractive"] = bool(panel.is_interactive())
    states["afterReturnDealRunning"] = bool(panel.deal_animation.is_running())
else:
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
    #: 回到发现页时“下一步”胶囊从灰白重播一遍填充；等它走完再取终态帧。
    if not wait_until(lambda: float(apply_pill.property("fill")) >= 0.999, 3000):
        raise RuntimeError("QML next button fill animation did not settle")
    pump(10)
    frames["from-rack-end"] = capture("from-rack-end")
    states["afterReturnPage"] = wizard.page
    states["afterReturnRows"] = wizard.discovery.rowCount()
    states["afterReturnInteractive"] = wizard.discovery.phase().value == "interactive"
    states["afterReturnDealRunning"] = bool(deal.property("running"))

motion["roundtrip"] = {{
    "transitionMs": entry_duration,
    "returnMs": return_duration,
    "framesMs": list({TRANSITION_FRAMES!r}),
}}

# ---- return (收牌): shared reverse timeline frozen at the same elapsed ----
#: “查找设备”卡片在清空结果后重新露出；先按静止帧（0 / 0）冻结，和旧归档同一条件。
_freeze_prompt(0.0, 0.0)
pump(5)
wait(60)
if frontend == "widgets":
    panel.back_btn.click()
    return_layer = panel.deal_animation
    if not return_layer.is_running():
        raise RuntimeError("Widgets return animation did not start")
    #: ``_start_return_reveal`` 排了 ``QTimer.singleShot(0)`` 在下一拍把牌堆目的地
    #: 对齐到“查找设备”按钮的最终位置；冻结前先让这一拍跑完，否则冻在旧布局上。
    pump(2)
    QTest.qWait(30)
    pump(2)
    return_layer._timer.stop()
else:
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

def freeze_return(elapsed_ms):
    if frontend == "widgets":
        layer = panel.deal_animation
        layer._timer.stop()
        layer._elapsed = float(elapsed_ms)
        layer.update()
    else:
        deal.freeze(float(elapsed_ms))

for elapsed in RETURN_FRAMES:
    freeze_return(elapsed)
    frames[f"return-{{elapsed:03d}}"] = capture(f"return-{{elapsed:03d}}")

if frontend == "widgets":
    panel.deal_animation.finish()
else:
    deal.finishNow()
pump(20)
if frontend == "qml":
    wizard.motionEnabled = False
    pump(20)
wait(120)
#: 收回后的“查找设备”卡片会重新 showEvent，Widgets 的帧计时器随之重启；再冻一次
#: 静止帧，终态才与旧归档的 idle 同一条件。
_freeze_prompt(0.0, 0.0)
pump(5)
wait(60)
frames["return-end"] = capture("return-end")
motion["return"] = {{
    "cards": return_count, "flipMs": RETURN_FLIP_MS,
    "flipStaggerMs": RETURN_FLIP_STAGGER_MS, "flyMs": RETURN_FLY_MS,
    "flyStaggerMs": RETURN_FLY_STAGGER_MS, "flipEndMs": return_flip_end,
    "totalMs": return_total, "framesMs": list(RETURN_FRAMES),
}}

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

# ---- 动效关闭行为 ------------------------------------------------------------
#: QML 有右上角动效开关，关闭后结果直接落位、清除立即完成（不播发牌 / 收牌）；
#: Widgets 入口没有这个开关，发牌/收牌恒播。
states["motionSwitchAvailable"] = frontend == "qml"
if frontend == "qml":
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
                  "motion": motion, "conditions": conditions}}, ensure_ascii=True))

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
    if set(widgets["frames"]) != set(qml["frames"]):
        raise RuntimeError(
            "The two captures produced different frame sets: "
            f"{sorted(widgets['frames'])} / {sorted(qml['frames'])}"
        )
    if widgets.get("motion") != qml.get("motion"):
        raise RuntimeError(
            f"Motion timelines differ: {widgets.get('motion')!r} / {qml.get('motion')!r}"
        )
    for key in ("afterReturnPage", "afterReturnRows", "afterReturnInteractive",
                "afterReturnDealRunning"):
        if widgets["states"].get(key) != qml["states"].get(key):
            raise RuntimeError(
                f"{key} differs: {widgets['states'].get(key)!r} / "
                f"{qml['states'].get(key)!r}"
            )
    if widgets["states"]["afterReturnDealRunning"]:
        raise RuntimeError("The discovery page replayed a deal after the rack round trip")
    if widgets["states"].get("motionSwitchAvailable") is not False:
        raise RuntimeError("The Widgets discovery entry is expected to have no motion switch")
    if qml["states"].get("motionSwitchAvailable") is not True:
        raise RuntimeError("The QML discovery entry is expected to expose the motion switch")
    if qml["states"].get("motionOffDealStarted"):
        raise RuntimeError("QML played a deal while motion was disabled")
    if qml["states"].get("motionOffClearRunning"):
        raise RuntimeError("QML played a return animation while motion was disabled")
    if qml["states"].get("motionOffInteractive") is not True:
        raise RuntimeError("QML did not land directly on the interactive result with motion off")
    if qml["states"].get("motionOffClearRows") != 0:
        raise RuntimeError("QML did not clear its rows immediately with motion off")
    if qml["states"].get("motionOffRows") != qml["states"].get("afterReturnRows"):
        raise RuntimeError(
            "The motion-off scan produced an unexpected card count: "
            f"{qml['states'].get('motionOffRows')!r}"
        )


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
