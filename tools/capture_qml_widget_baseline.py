"""Capture the QML phase-0 baseline through the independent Qt Quick window.

H11 retired the mixed Widgets window and all Widgets page hosts.  This tool
therefore captures only the independent Qt Quick production entry
(``build_configuration_window``); historical Widgets screenshots are reproduced
from the archived commits.  ``--measurement-parity`` and the legacy parity
flags are retired and exit with an explicit notice.

Run from the repository root with the interpreter configured in .env::

    & $python tools/capture_qml_widget_baseline.py

Captures are isolated under a fresh ``artifacts/parity/<commit>/`` directory.
The completed directory can be copied to the versioned baseline archive under
``docs/``; failed captures are removed instead of looking like a usable
baseline.  No real discovery or instrument connection is made.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import evidence_path, output_argument
from infrastructure.runtime import validate_python_interpreter, python_version_supported
from infrastructure.filesystem.line_endings import canonical_file_sha256

INTERPRETER = Path(sys.executable).resolve()
WINDOW_SIZE = (1280, 820)
PAGES = (
    "rack", "power", "test_configuration",
    "cable_loss", "driver_mapping", "amplifier",
)
STAGE_BY_PAGE = {
    "cable_loss": "cable_loss",
    "driver_mapping": "driver_mapping",
    "amplifier": "amplifier",
}
SOURCE_FILES = {
    "rack": [
        "presentation/qt/quick/configuration_window.py",
        "presentation/qt/quick/rack.py",
        "presentation/qt/quick/rack_session.py",
        "presentation/qt/quick/RackOverview.qml",
    ],
    "power": [
        "presentation/qt/quick/configuration_window.py",
        "presentation/qt/quick/power_edit_session.py",
        "presentation/qt/quick/PowerConfigurationForm.qml",
        "presentation/qt/quick/PowerCard.qml",
    ],
    "test_configuration": [
        "presentation/qt/quick/configuration_window.py",
        "presentation/qt/quick/test_edit_session.py",
        "presentation/qt/quick/TestConfigurationFormPage.qml",
        "presentation/qt/quick/TestConfigurationForm.qml",
    ],
    "cable_loss": [
        "presentation/qt/quick/configuration_window.py",
        "presentation/qt/quick/measurement_session.py",
        "presentation/qt/quick/WorkspaceSurface.qml",
    ],
    "driver_mapping": [
        "presentation/qt/quick/configuration_window.py",
        "presentation/qt/quick/measurement_session.py",
        "presentation/qt/quick/WorkspaceSurface.qml",
    ],
    "amplifier": [
        "presentation/qt/quick/configuration_window.py",
        "presentation/qt/quick/measurement_session.py",
        "presentation/qt/quick/WorkspaceSurface.qml",
    ],
}
TEST_FILES = {
    "rack": [
        "tests/integration/test_independent_configuration_wizard.py",
        "tests/ui/test_quick_stage_rail.py",
    ],
    "power": [
        "tests/ui/test_quick_power_card.py",
        "tests/integration/test_independent_configuration_wizard.py",
    ],
    "test_configuration": [
        "tests/ui/test_quick_power_scan_edit.py",
        "tests/integration/test_independent_configuration_wizard.py",
    ],
    "cable_loss": [
        "tests/integration/test_independent_configuration_wizard.py",
        "tests/ui/test_cable_loss_projection.py",
    ],
    "driver_mapping": [
        "tests/integration/test_independent_configuration_wizard.py",
        "tests/ui/test_calibration_selection.py",
    ],
    "amplifier": [
        "tests/integration/test_independent_configuration_wizard.py",
        "tests/ui/test_amplifier_session_shared.py",
    ],
}

def _prepare_fixture(root: Path, *, no_driver: bool = False) -> None:
    root.mkdir(parents=True, exist_ok=True)
    mock = root / "config.mock.json"
    shutil.copy2(PROJECT_ROOT / mock.name, mock)
    config = json.loads(mock.read_text(encoding="utf-8"))
    if no_driver:
        config["driver_mode"]["enabled"] = False
        config["power_supply_assignment"]["driver_amplifier"]["power_plan"]["power_sequence"] = []
        for key in ("test_plan", "run_mapping"):
            config.pop(key, None)
        mock.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    bindings = config["device_bindings"]
    devices = [(role, bindings[role]) for role in ("signal_generator", "spectrum_analyzer")]
    power_ids = ("DP8B1519", "DP8B0885")
    devices.extend(("power_supply", {**bindings["power_supplies"][key], "label": key})
                   for key in power_ids)
    document = {"schema_version": 4, "instruments": [
        {"vendor": item["vendor"], "model": item["model"], "full_code": item["full_code"],
         "label": item["label"], "role": role, "status": "online", "current_ip": item["last_ip"],
         "known_ips": [{"ip": item["last_ip"], "idn_port": item["last_port"],
                        "scpi_port": item["last_port"], "visa_address": item["visa_address"]}]}
        for role, item in devices
    ]}
    (root / "instruments.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    # Keep the editable draft in the GUI format; the full bundled Mock stays intact.
    for key in ("test_plan", "run_mapping"):
        config.pop(key, None)
    for section in (config["instruments"], bindings):
        section["power_supplies"] = {key: section["power_supplies"][key] for key in power_ids}
    config["power_supply_assignment"]["driver_amplifier"]["power_plan"]["power_sequence"] = []
    (root / "config.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.copytree(PROJECT_ROOT / "mock_data", root / "mock_data", dirs_exist_ok=True)
    if no_driver:
        # The capture injects its own fixed sweep and never consumes these readings.
        # Keep Mock preflight's scenario and upstream calibration metadata consistent.
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            directory = root / "mock_data" / stage
            scenario_path = directory / "scenario.json"
            scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
            scenario["source_config"]["driver_enabled"] = False
            scenario_path.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
            readings = directory / "readings.json"
            document = json.loads(readings.read_text(encoding="utf-8"))
            document["source"]["scenario_sha256"] = canonical_file_sha256(scenario_path)
            if stage == "amplifier":
                document["source"].update(driver_mapping_result=None, driver_mapping_sha256=None)
            readings.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


_CHILD_TEMPLATE = r"""\
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from unittest.mock import patch

root_dir = Path(@@PROJECT_ROOT@@)
sys.path.insert(0, str(root_dir))
fixture = Path(@@FIXTURE@@)
output = Path(@@OUTPUT@@)
page_name = @@PAGE@@
stage = @@STAGE@@

os.environ["QT_QUICK_BACKEND"] = "software"

from PySide6.QtCore import qVersion
from PySide6.QtGui import QCursor, QFontInfo, QGuiApplication
from PySide6.QtTest import QTest
from infrastructure.discovery.instrument_discovery import SCAN_MODE_SIMULATED, build_scanner
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from infrastructure.discovery.simulated_network import demo_idn_responses

paths = PathService(fixture)
registry = InstrumentRegistry.load(paths.instruments_file)

def fixed_scanner_factory(mode):
    if mode != SCAN_MODE_SIMULATED:
        raise RuntimeError("Baseline only permits simulated discovery")
    return build_scanner(
        registry=registry,
        mode=SCAN_MODE_SIMULATED,
        responses=demo_idn_responses(registry),
        timeout_s=0.01,
    )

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
window.resize(*@@WINDOW_SIZE@@)
window.show()
app.processEvents()

QCursor.setPos(window.screen().availableGeometry().bottomRight())

def pump(count=20):
    for _ in range(count):
        app.processEvents()

def settle_qml_transition():
    pump()
    overlay = quick_control(window, "wizardCardTransition")
    deadline = monotonic() + 5
    while overlay.property("running") and monotonic() < deadline:
        QTest.qWait(20)
    if overlay.isVisible():
        raise RuntimeError(f"Wizard transition still visible on {wizard.page}")

def capture(name):
    pump()
    overlay = quick_control(window, "wizardCardTransition")
    if overlay.property("running") or overlay.isVisible():
        raise RuntimeError("QML wizard transition is still active")
    QTest.qWait(360 if stage else 80)
    image = window.grabWindow()
    target = output / f"{name}-qml.png"
    if tuple(window.size().toTuple()) != @@WINDOW_SIZE@@ or image.isNull():
        raise RuntimeError(f"Invalid capture geometry: {window.size()} {image.size()}")
    if not image.save(str(target)):
        raise RuntimeError(f"Screenshot failed: {target} {image.size()}")
    if page_name == "rack":
        page_state = {"slots": wizard.rack.slots()}
    elif page_name == "power":
        page_state = {"supplies": {supply: {channel: device["channels"][channel]["mode"]
            for channel in ("CH1", "CH2")} for supply, device in
            wizard.power.devices.items()}}
    elif page_name == "test_configuration":
        page_state = {"driver_mode": wizard.test.driver_mode_requested(),
                      "dut_channel": wizard.power.devices["DP8B1519"]["channels"]["CH2"]["mode"]}
    else:
        page_state = {"mock": wizard.coordinator.is_mock_mode(),
                      "simulated_run": wizard.coordinator.is_simulated_run_active(),
                      "busy": wizard.coordinator.controller.is_busy}
    metadata = {
        "file": target.name, "width": image.width(), "height": image.height(),
        "devicePixelRatio": image.devicePixelRatio(),
        "windowGeometry": list(window.geometry().getRect()),
        "clientSize": list(window.size().toTuple()),
        "logicalDpi": window.screen().logicalDotsPerInch(),
        "screenGeometry": list(window.screen().geometry().getRect()),
        "availableGeometry": list(window.screen().availableGeometry().getRect()),
        "font": app.font().toString(),
        "fontFamilies": app.font().families(), "resolvedFont": QFontInfo(app.font()).family(),
        "qt": qVersion(), "platform": app.platformName(),
        "page": page_name,
        "motionEnabled": wizard.motionEnabled,
        "pageState": page_state,
    }
    if page_name == "rack":
        if page_state["slots"] != {"DP8B1519": 0, "DP8B0885": 1}:
            raise RuntimeError(f"Unexpected rack state: {page_state}")
    elif page_name == "power":
        expected_modes = {supply: {"CH1": "off", "CH2": "off"}
                          for supply in ("DP8B1519", "DP8B0885")}
        if page_state["supplies"] != expected_modes:
            raise RuntimeError(f"Unexpected power state: {page_state}")
    elif page_name == "test_configuration":
        if page_state != {"driver_mode": True, "dut_channel": "dut"}:
            raise RuntimeError(f"Unexpected test-configuration state: {page_state}")
    elif stage:
        if page_state["mock"] is not True or page_state["simulated_run"] is not True or page_state["busy"] is not False:
            raise RuntimeError(f"Unexpected simulated workbench state: {page_state}")
    return metadata

def run_discovery(driver_enabled=True):
    wizard.start_session(driver_enabled)
    wizard.discovery.request("scan")
    worker = wizard.discovery.worker
    if worker is None or not worker.wait(5000):
        raise RuntimeError("Simulated QML discovery did not finish")
    pump(20)
    wizard.discovery.request("all")
    if len(wizard.discovery.selectedCards) != 4:
        raise RuntimeError("No selectable QML fixture devices")
    pump(10)

def continue_from_discovery():
    wizard.discovery.request("apply")
    if wizard.page != "rack":
        raise RuntimeError(f"Could not apply QML discovery (page={wizard.page})")
    settle_qml_transition()
    pump(10)

def set_slots():
    assignments = {"DP8B1519": 0, "DP8B0885": 1}
    for supply, index in assignments.items():
        wizard.rack.place(supply, index)
    actual = wizard.rack.slots()
    if actual != assignments:
        raise RuntimeError(f"Unexpected rack slots: {actual}")

def open_power():
    wizard.rack.request("next")
    settle_qml_transition()
    supplies = wizard.power.supplies
    if set(supplies) != {"DP8B1519", "DP8B0885"}:
        raise RuntimeError(f"Unexpected power supplies: {list(supplies)}")
    pump(10)

def set_dut_channel():
    wizard.power.role("DP8B1519", "CH2", "dut")

def open_test_configuration():
    set_dut_channel()
    wizard.power.request("next")
    pump(10)

def open_measurement_stage(stage):
    coordinator = wizard.coordinator
    snapshot, = coordinator.configuration_snapshots.list()
    wizard.load_snapshot(snapshot)
    if not coordinator.is_mock_mode():
        raise RuntimeError("Refusing to finalize outside Mock mode")

    def reject_real_connection(_run):
        raise AssertionError("Capture attempted a real instrument connection")

    coordinator._instrument_worker_factory = reject_real_connection
    from app.simulation_runtime import prepare_simulated_run as prepare_simulated_run_for_capture
    fixed_run_time = datetime(2026, 12, 1, 2, 32, tzinfo=timezone.utc)
    with patch(
        "app.qt_composition.prepare_simulated_run",
        side_effect=lambda candidate, match, **kwargs: prepare_simulated_run_for_capture(
            candidate, match, **{**kwargs, "now": fixed_run_time},
        ),
    ):
        wizard.test.request("finalize")
        wizard.workspace.navigate(stage)
    if not coordinator.is_simulated_run_active() or coordinator.controller.is_busy:
        raise RuntimeError("Mock workbench did not reach connected idle state")
    pump(10)

if stage:
    open_measurement_stage(stage)
else:
    run_discovery()
    continue_from_discovery()
    set_slots()
    if page_name != "rack":
        open_power()
        if page_name == "test_configuration":
            open_test_configuration()

expected = stage or ("test" if page_name == "test_configuration" else page_name)
if wizard.page != expected:
    raise RuntimeError(f"Wrong QML page for {page_name}: {wizard.page}")

record = capture(page_name)
print(json.dumps(record, ensure_ascii=True))
wizard._close_approved = True
wizard.close_binding.requestClose()
wizard._close_approved = False
pump(10)
if window.isVisible():
    raise RuntimeError("Production QML window refused to close")
engine.deleteLater()
pump(5)
"""


def _child_source(fixture: Path, page: str, output: Path) -> str:
    return (
        _CHILD_TEMPLATE
        .replace("@@PROJECT_ROOT@@", repr(str(PROJECT_ROOT)))
        .replace("@@FIXTURE@@", repr(str(fixture)))
        .replace("@@OUTPUT@@", repr(str(output)))
        .replace("@@PAGE@@", repr(page))
        .replace("@@STAGE@@", repr(STAGE_BY_PAGE.get(page)))
        .replace("@@WINDOW_SIZE@@", repr(WINDOW_SIZE))
    )


def _run_capture(page: str, fixture: Path, output: Path) -> dict:
    environment = dict(os.environ)
    environment["QT_QUICK_BACKEND"] = "software"
    environment["PYTHONIOENCODING"] = "utf-8"
    environment.pop("QT_QPA_PLATFORM", None)
    conda_bin = INTERPRETER.parent / "Library" / "bin"
    environment["PATH"] = os.pathsep.join(
        [str(INTERPRETER.parent), str(conda_bin), environment.get("PATH", "")]
    )
    try:
        with TemporaryDirectory(prefix="qml-parity-child-") as temporary:
            script_path = Path(temporary) / f"qml_{page}.py"
            script_path.write_text(_child_source(fixture, page, output), encoding="utf-8")
            completed = subprocess.run(
                [str(INTERPRETER), str(script_path)],
                cwd=PROJECT_ROOT, env=environment,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=180,
            )
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout or ""
        stderr = error.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        raise RuntimeError(
            f"qml/{page} exceeded the 180-second capture limit:\n{stdout}\n{stderr}"
        ) from error
    if completed.returncode:
        raise RuntimeError(
            f"qml/{page} failed (exit {completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise RuntimeError(f"qml/{page} returned no capture metadata:\n{completed.stdout}")
    return json.loads(lines[-1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=output_argument,
                        help="New output directory (default: artifacts/parity/<HEAD>/<run-id>)")
    parser.add_argument("--page", choices=PAGES, action="append")
    parser.add_argument("--measurement-parity", action="store_true",
                        help="已随 H11 退役；历史测量对比请按归档提交复现")
    parser.add_argument("--rack-parity", action="store_true",
                        help="已随 H9a 退役；用于输出按归档提交复现排布对比的说明")
    parser.add_argument("--power-parity", action="store_true",
                        help="已随 H9b 退役；用于输出按归档提交复现电源对比的说明")
    parser.add_argument("--test-configuration-parity", action="store_true",
                        help="已随 H10 退役；用于输出按归档提交复现测试配置对比的说明")
    parser.add_argument("--history-parity", action="store_true",
                        help="已随 H6 退役；用于输出按归档提交复现历史基线的说明")
    parser.add_argument("--no-driver", action="store_true",
                        help="使用无驱放 Mock fixture（仅 --page amplifier）")
    args = parser.parse_args(argv)
    if args.rack_parity:
        parser.error("--rack-parity 的 Widgets 排布页已在 H9a 退役；历史排布对比请按归档提交复现")
    if args.power_parity:
        parser.error("--power-parity 的 Widgets 电源页已在 H9b 退役；历史电源对比请按归档提交复现")
    if args.test_configuration_parity:
        parser.error("--test-configuration-parity 的 Widgets 测试配置页已在 H10 退役；历史测试配置对比请按归档提交复现")
    if args.history_parity:
        parser.error("--history-parity 的 Widgets 基线页已在 H6 退役；历史 Widgets 对比请按归档提交复现")
    if args.measurement_parity:
        parser.error("--measurement-parity 的 Widgets 测量页已在 H11 退役；历史 Widgets 对比请按归档提交复现")
    if args.no_driver and (not args.page or args.page != ["amplifier"]):
        parser.error("--no-driver requires --page amplifier")
    for check in (validate_python_interpreter, python_version_supported):
        valid, detail = check()
        if not valid:
            parser.error(detail)

    current_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    output = args.output or evidence_path(f"parity/{current_commit}")
    if output.exists():
        parser.error(f"Capture directory already exists; choose a new --output: {output}")
    output.mkdir(parents=True)
    selected_pages = tuple(dict.fromkeys(args.page or PAGES))
    records = {}
    try:
        for page in selected_pages:
            with TemporaryDirectory(prefix="fixture-", dir=output) as directory:
                fixture = Path(directory)
                _prepare_fixture(fixture, no_driver=args.no_driver)
                print(f"Capturing {page}/qml ...", flush=True)
                records[f"{page}.qml"] = _run_capture(page, fixture, output)
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise

    common = {
        "baseline_commit": current_commit,
        "no_driver": args.no_driver,
        "capture_tool": "tools/capture_qml_widget_baseline.py",
        "window_client_size_logical_px": list(WINDOW_SIZE),
        "fixture": "Each capture gets a fresh temporary data root. The tracked config.mock.json and mock_data/ supply the bundled Mock run. The editable draft and simulated registry are derived from config.mock.json with two supplies.",
        "data_state": "The prerequisite discovery step runs through the shared QML DiscoverySession and selects the four fixture devices. Rack page: DP8B1519 in slot 0 and DP8B0885 in slot 1. Power page: both supplies and both channels OFF. Test configuration page: driver mode enabled; the preceding flow sets DP8B1519 CH2 to DUT before entering the page. Measurement pages: bundled Mock connected, idle, no measurement results.",
        "hardware": "The scanner is explicitly built in SCAN_MODE_SIMULATED using demo_idn_responses from the temporary fixture registry. No TCP scan, VISA resource, or real instrument connection is used.",
        "production_assembly": "Independent Qt Quick production entry only (build_configuration_window, launched by launcher.py default and --quick-preview). The mixed Widgets window and Widgets page hosts were retired in H11; historical Widgets baselines are reproduced from archived commits.",
        "capture": "Fresh process per capture. Full 1280x820 logical client area via QQuickWindow.grabWindow; Qt Quick software rendering, native Windows platform.",
        "animations": "Static QML end states; wizard motion is disabled before display but the production motion toggle remains visible. Wizard transitions are checked for a settled state before each grab.",
        "source_files": {page: SOURCE_FILES[page] for page in selected_pages},
        "tests": {page: TEST_FILES[page] for page in selected_pages},
        "screenshots": records,
        "baseline_status": "qml_only_baseline",
    }
    source_digests = {}
    for paths in common["source_files"].values():
        for relative in paths:
            source_digests[relative] = hashlib.sha256(
                (PROJECT_ROOT / relative).read_bytes()
            ).hexdigest()
    for paths in common["tests"].values():
        for relative in paths:
            source_digests[relative] = hashlib.sha256(
                (PROJECT_ROOT / relative).read_bytes()
            ).hexdigest()
    capture_tool = Path(__file__).resolve()
    source_digests[capture_tool.relative_to(PROJECT_ROOT).as_posix()] = hashlib.sha256(
        capture_tool.read_bytes()
    ).hexdigest()
    fixture_digests = {}
    for path in (PROJECT_ROOT / "config.mock.json", *(PROJECT_ROOT / "mock_data").rglob("*")):
        if path.is_file():
            fixture_digests[path.relative_to(PROJECT_ROOT).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    reference = records[f"{selected_pages[0]}.qml"]
    common.update({
        "capture_generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "working_tree_status": subprocess.run(
            ["git", "status", "--porcelain=v1"], cwd=PROJECT_ROOT,
            capture_output=True, text=True, check=True,
        ).stdout.splitlines(),
        "source_digests_sha256": source_digests,
        "fixture_digests_sha256": fixture_digests,
        "capture_conditions": {
            "window_client_size_logical_px": list(WINDOW_SIZE),
            "screen_geometry": reference["screenGeometry"],
            "available_geometry": reference["availableGeometry"],
            "window_geometry": reference["windowGeometry"],
            "logical_dpi": reference["logicalDpi"],
            "device_pixel_ratio": reference["devicePixelRatio"],
            "font": reference["font"],
            "resolved_font": reference["resolvedFont"],
            "qt": reference["qt"],
            "platform": reference["platform"],
            "qt_quick_backend": "software",
            "motion_enabled": False,
        },
        "capture_verification": {
            "page_count": len(selected_pages),
            "screenshot_count": len(records),
            "all_frontends_use_static_motion": all(
                not record["motionEnabled"] for record in records.values()
            ),
        },
    })
    (output / "baseline.json").write_text(
        json.dumps(common, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        "# QML 逐页视觉基线（独立 Qt Quick 生产入口）",
        "",
        f"- 基准提交：`{current_commit}`。",
        f"- 客户区：{WINDOW_SIZE[0]} × {WINDOW_SIZE[1]} 逻辑像素；实际屏幕、DPI、DPR、字体和 Qt 版本见 `baseline.json`。",
        "- 配置：独立 QML 入口使用隔离 fixture 根；扫描走固定模拟响应，不使用正式数据根、不连接真实仪器。",
        "- H11 已退役混合 Widgets 窗口与旧页面宿主；历史 Widgets 截图按归档提交复现。",
        "- 原始截图与 `sha256.json` 保存在本目录。",
        "",
        "| 页面 | QML 截图 | 状态 |",
        "| --- | --- | --- |",
    ]
    for page in selected_pages:
        record = records[f"{page}.qml"]
        lines.append(
            f"| {page} | `{Path(record['file']).name}` {record['width']}×{record['height']} | QML-only |"
        )
    lines.extend([
        "",
        "## 复现",
        "",
        "```powershell",
        f"& '{INTERPRETER}' tools/capture_qml_widget_baseline.py",
        "```",
        "",
    ])
    (output / "README.md").write_text("\n".join(lines), encoding="utf-8")
    hashes = {}
    for path in sorted(output.glob("*.png")):
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (output / "sha256.json").write_text(
        json.dumps(hashes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Baseline report: {output / 'README.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
