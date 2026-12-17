"""Capture production QML welcome-page animation frames.

H7 退役 Widgets 欢迎页后，脚本只走独立 QML 生产入口
（``build_configuration_window``）记录欢迎页静止、悬停、按下、折返与焦点帧；
Widgets 侧欢迎基线按归档提交复现，不再在本脚本重建旧控件。

The capture uses the same temporary Mock fixture and 1280x820 client area as
the phase-0 baseline, in a fresh process so event loops cannot affect each other.

Run from the repository root with the locked project interpreter::

    & $python tools/capture_welcome_interaction.py --output artifacts/parity/welcome-interaction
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

# ``tools`` is a source directory rather than an installed package.  Add the
# repository root before importing the phase-0 fixture helper so this script
# works both as ``python tools/...py`` and from an IDE.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import output_argument
from tools.capture_qml_widget_baseline import (
    INTERPRETER,
    WINDOW_SIZE,
    _prepare_fixture,
)


def _child_source(fixture: Path, output: Path) -> str:
    return f'''\
import json
import os
import sys
from pathlib import Path
from time import monotonic

root_dir = Path({str(PROJECT_ROOT)!r})
sys.path.insert(0, str(root_dir))

os.environ["QT_QUICK_BACKEND"] = "software"

from PySide6.QtCore import QPoint, QPointF, QCoreApplication, QEvent, QRect, Qt, qVersion
from PySide6.QtGui import QFontInfo
from PySide6.QtTest import QTest
from infrastructure.filesystem.paths import PathService

fixture = Path({str(fixture)!r})
output = Path({str(output)!r})

paths = PathService(fixture)
from PySide6.QtGui import QGuiApplication
from presentation.qt.quick.configuration_window import build_configuration_window
from tests.support.quick_controls import quick_control

app = QGuiApplication([])
app.setApplicationName("PA自动测试系统")
app.setApplicationVersion("1.0")
app.setOrganizationName("PA Test Lab")
engine, window, wizard = build_configuration_window(paths=paths)
window.resize(*{WINDOW_SIZE!r})
window.show()
app.processEvents()
title, subtitle, *buttons, load = (quick_control(window, name) for name in (
    "welcomeTitle", "welcomeSubtitle", "welcomeWithoutDriver", "welcomeWithDriver", "welcomeLoadSnapshot",
))
page = title.parentItem().parentItem()
surface = window
origin = lambda item: item.mapToScene(QPointF()).toPoint()
motion_toggle_visible = quick_control(window, "wizardMotion").isVisible()

if tuple(window.size().toTuple()) != {WINDOW_SIZE!r}:
    raise RuntimeError(f"Unexpected client size: {{window.size()}}")
if motion_toggle_visible:
    raise RuntimeError("Welcome page still exposes the motion toggle")

def rect(item):
    return QRect(origin(item), item.size().toSize())

def move(position):
    trigger = monotonic()
    QTest.mouseMove(surface, position)
    app.processEvents()
    return trigger

def wait(milliseconds):
    QTest.qWait(milliseconds)
    app.processEvents()

def progress():
    return button.property("sweep"), button.property("foregroundProgress")

def capture(name, trigger=None):
    image = window.grabWindow()
    elapsed = round(1000 * (monotonic() - trigger)) if trigger is not None else None
    fill, foreground = progress()
    if image.isNull():
        raise RuntimeError("Could not grab qml window")
    dpr = image.devicePixelRatio()
    crop = QRect(*(round(value * dpr) for value in crop_rect.getRect()))
    image = image.copy(crop)
    target = output / f"qml-{{name}}.png"
    if not image.save(str(target)):
        raise RuntimeError(f"Could not save {{target}}")
    return {{
        "file": target.name,
        "fill": round(float(fill), 4),
        "foreground": round(float(foreground), 4),
        "elapsedMs": elapsed,
    }}

button = buttons[0]
centre = rect(button).center()
outside = QPoint(2, 2)
crop_rect = rect(button).united(rect(buttons[1])).united(rect(load)).adjusted(-8, -8, 8, 8)
move(outside)
wait(750)
frames = {{"rest": capture("rest")}}
trigger = move(centre)
wait(170)
frames["enter-middle"] = capture("enter-middle", trigger)
wait(580)
frames["hover"] = capture("hover", trigger)
QTest.mousePress(surface, Qt.MouseButton.LeftButton, pos=centre)
wait(32)
if not button.property("down"):
    raise RuntimeError("Mode button did not enter pressed state")
frames["pressed"] = capture("pressed")
move(outside)
QTest.mouseRelease(surface, Qt.MouseButton.LeftButton, pos=outside)
wait(750)

trigger = move(centre)
wait(320)
frames["interrupted"] = capture("interrupted", trigger)
trigger = move(outside)
wait(48)
frames["reverse-middle"] = capture("reverse-middle", trigger)
wait(750)
frames["reverse-end"] = capture("reverse-end", trigger)

move(centre)
wait(120)
if not 0 < progress()[0] < 1:
    raise RuntimeError("Expected an active animation before disabling motion")
wizard.motionEnabled = False
if progress() != (1, 1):
    raise RuntimeError("Turning motion off did not snap to hover")
move(outside)
if progress() != (0, 0):
    raise RuntimeError("Turning motion off did not preserve immediate hover exit")

window.requestActivate()
buttons[1].forceActiveFocus()
wait(32)
QTest.keyClick(surface, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
wait(32)
if not button.property("visualFocus"):
    raise RuntimeError("Expected keyboard focus indicator")
frames["focus"] = capture("focus")

geometry = {{name: rect(item).getRect() for name, item in zip(
    ("page", "title", "subtitle", "withoutDriver", "withDriver", "load"),
    (page, title, subtitle, *buttons, load),
)}}
conditions = {{
    "clientSize": window.size().toTuple(),
    "devicePixelRatio": float(window.devicePixelRatio()),
    "logicalDpi": window.screen().logicalDotsPerInch(),
    "font": app.font().toString(),
    "fontFamily": QFontInfo(app.font()).family(),
    "platform": app.platformName(),
    "qt": qVersion(),
}}

print(json.dumps({{"frames": frames, "geometry": geometry, "conditions": conditions,
                  "crop": crop_rect.getRect()}}, ensure_ascii=True))

wizard._close_approved = True
wizard.close_binding.requestClose()
wizard._close_approved = False
wait(50)
if window.isVisible():
    raise RuntimeError("Production QML window refused to close")
engine.deleteLater()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
'''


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
            timeout=120,
        )
    finally:
        script_path.unlink(missing_ok=True)
    if completed.returncode:
        raise RuntimeError(
            f"qml interaction capture failed (exit {completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    records = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not records:
        raise RuntimeError("qml interaction capture returned no metadata")
    return json.loads(records[-1])


def _validate(records):
    qml = records["qml"]
    frames = qml["frames"]
    for axis in ("fill", "foreground"):
        points = [frames[name][axis] for name in (
            "rest", "enter-middle", "hover", "interrupted", "reverse-middle", "reverse-end",
        )]
        start, middle, end, reverse_start, reverse_middle, reverse_end = points
        if not (start == reverse_end == 0 < middle < end == 1
                and 0 < reverse_middle < reverse_start <= 1):
            raise RuntimeError(f"Invalid qml {axis} sequence: {points}")
    if not frames["interrupted"]["fill"] < 1:
        raise RuntimeError("qml did not reverse before the hover animation settled")
    for name, box in qml["geometry"].items():
        if len(box) != 4 or box[2] <= 0 or box[3] <= 0:
            raise RuntimeError(f"Invalid qml geometry for {name}: {box}")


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
        hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in sorted(output.glob("*.png"))}
        (output / "metadata.json").write_text(
            json.dumps({"frontends": records, "sha256": hashes}, indent=2) + "\n", encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    print(f"Interaction evidence: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
