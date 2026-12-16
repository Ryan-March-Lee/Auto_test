"""Capture paired welcome-page animation frames from the production assemblies.

The QML side runs the independent Qt Quick production entry
(``build_configuration_window``); the Widgets baseline side uses the internal
``MainWindow`` baseline factory retained for baseline review/archived-commit
reproduction.  ``launcher.py --widgets`` is retired and is not used here.

The capture uses the same temporary Mock fixture and 1280x820 client area as the
phase-0 baseline.  Each frontend is run in a fresh process so the Widgets and
Qt Quick event loops cannot affect one another.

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


def _child_source(frontend: str, fixture: Path, output: Path) -> str:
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
frontend = {frontend!r}

paths = PathService(fixture)
if frontend == "widgets":
    from presentation.qt.main_window import MainWindow, build_application

    app = build_application([])
    window = MainWindow(paths=paths)
    window._confirm_exit = lambda: True
    window.resize(*{WINDOW_SIZE!r})
    window.show()
    app.processEvents()
    page = window.welcome_page
    title, subtitle, *buttons, load = page._title, page._subtitle, *page._buttons, page._load_link
    surface = window.windowHandle()
    origin = lambda item: item.mapTo(window, QPoint())
    motion_toggle_visible = False
else:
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
    return QRect(origin(item), item.size().toSize() if frontend == "qml" else item.size())

def move(position):
    trigger = monotonic()
    QTest.mouseMove(surface, position)
    app.processEvents()
    return trigger

def wait(milliseconds):
    QTest.qWait(milliseconds)
    app.processEvents()

def progress():
    if frontend == "widgets":
        return button._fill, button._foreground
    return button.property("sweep"), button.property("foregroundProgress")

def capture(name, trigger=None):
    image = window.grab() if frontend == "widgets" else window.grabWindow()
    elapsed = round(1000 * (monotonic() - trigger)) if trigger is not None else None
    fill, foreground = progress()
    if image.isNull():
        raise RuntimeError(f"Could not grab {{frontend}} window")
    dpr = image.devicePixelRatio()
    crop = QRect(*(round(value * dpr) for value in crop_rect.getRect()))
    image = image.copy(crop)
    target = output / f"{{frontend}}-{{name}}.png"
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
if not (button.isDown() if frontend == "widgets" else button.property("down")):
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

if frontend == "qml":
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

if frontend == "widgets":
    window.activateWindow()
    buttons[1].setFocus()
else:
    window.requestActivate()
    buttons[1].forceActiveFocus()
wait(32)
QTest.keyClick(surface, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
wait(32)
if not (button._focus_visible if frontend == "widgets" else button.property("visualFocus")):
    raise RuntimeError("Expected keyboard focus indicator")
frames["focus"] = capture("focus")

geometry = {{name: rect(item).getRect() for name, item in zip(
    ("page", "title", "subtitle", "withoutDriver", "withDriver", "load"),
    (page, title, subtitle, *buttons, load),
)}}
conditions = {{
    "clientSize": window.size().toTuple(),
    "devicePixelRatio": float(window.devicePixelRatioF() if frontend == "widgets" else window.devicePixelRatio()),
    "logicalDpi": window.screen().logicalDotsPerInch(),
    "font": app.font().toString(),
    "fontFamily": QFontInfo(app.font()).family(),
    "platform": app.platformName(),
    "qt": qVersion(),
}}

print(json.dumps({{"frames": frames, "geometry": geometry, "conditions": conditions,
                  "crop": crop_rect.getRect()}}, ensure_ascii=True))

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
    engine.deleteLater()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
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
            timeout=120,
        )
    finally:
        script_path.unlink(missing_ok=True)
    if completed.returncode:
        raise RuntimeError(
            f"{frontend} interaction capture failed (exit {completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    records = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not records:
        raise RuntimeError(f"{frontend} interaction capture returned no metadata")
    return json.loads(records[-1])


def _validate(records):
    widgets, qml = records["widgets"], records["qml"]
    if widgets["conditions"] != qml["conditions"]:
        raise RuntimeError("The two captures used different display conditions")
    for name, expected in widgets["geometry"].items():
        actual = qml["geometry"][name]
        if any(abs(a - b) > 2 for a, b in zip(expected, actual)):
            raise RuntimeError(f"Geometry mismatch for {name}: {expected} / {actual}")
    for frontend, record in records.items():
        frames = record["frames"]
        for axis in ("fill", "foreground"):
            points = [frames[name][axis] for name in (
                "rest", "enter-middle", "hover", "interrupted", "reverse-middle", "reverse-end",
            )]
            start, middle, end, reverse_start, reverse_middle, reverse_end = points
            if not (start == reverse_end == 0 < middle < end == 1
                    and 0 < reverse_middle < reverse_start <= 1):
                raise RuntimeError(f"Invalid {frontend} {axis} sequence: {points}")
        if not frames["interrupted"]["fill"] < 1:
            raise RuntimeError(f"{frontend} did not reverse before the hover animation settled")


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
