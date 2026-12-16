"""Capture the QML/Widgets phase-0 baseline through production window assemblies.

The QML side uses the independent Qt Quick production entry
(``build_configuration_window``).  The Widgets baseline side uses the internal
``MainWindow`` baseline factory retained for baseline review and archived-commit
reproduction; ``launcher.py --widgets`` is retired and is not used here.

Run from the repository root with the interpreter configured in .env::

    & $python tools/capture_qml_widget_baseline.py

Captures are isolated by frontend under a fresh ``artifacts/parity/<commit>/``
directory.  The completed directory can be copied to the versioned baseline
archive under ``docs/``; failed captures are removed instead of looking like a
usable baseline.
No real discovery or instrument connection is made.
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
    "welcome", "discovery", "rack", "power", "test_configuration",
    "cable_loss", "driver_mapping", "amplifier", "history",
)
STAGE_BY_PAGE = {
    "cable_loss": "cable_loss",
    "driver_mapping": "driver_mapping",
    "amplifier": "amplifier",
    "history": "visualization",
}
OBSERVED_DIFFERENCES = {
    "welcome": [
        "静态截图中 QML 右上角仍显示生产动效开关“开启动效”；Widgets 窗口没有对应悬浮控件。",
    ],
    "discovery": [
        "两端均显示四台可选设备和一台未知设备；卡片宽度、图片比例、操作区几何位置及返回链接位置存在可见差异。",
    ],
    "rack": [
        "两端的两台电源格位及仪器链路一致；QML 动效开关与页脚状态控件的表达不同。",
    ],
    "power": [
        "两端均显示 DP8B1519、DP8B0885 且四个通道均为 OFF；卡片文字度量、间距、阴影和控件细节仍待量测。",
    ],
    "test_configuration": [
        "两端主要表单事实和分区均存在；顶栏操作入口及细部宽度/间距仍有差异。",
    ],
    "cable_loss": [
        "两端内容与几何已按单页门槛对照；保留文本字形栅格差（抗锯齿/字重），曲线区跨端逐像素最大 1 级。",
    ],
    "driver_mapping": [
        "QML 图表绘制区被压缩在结果面的底部，Widgets 则使用可用结果高度；这是阻断级布局差异。",
    ],
    "amplifier": [
        "QML 图表绘制区被压缩在结果面的底部，Widgets 则使用可用结果高度；这是阻断级布局差异。",
    ],
    "history": [
        "QML 历史空态缺少 Widgets 左侧完整的操作/频点控件布局。",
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


def _child_source(frontend: str, fixture: Path, page: str, output: Path,
                  measurement_parity: bool = False, rack_parity: bool = False,
                  power_parity: bool = False,
                  test_configuration_parity: bool = False,
                  history_parity: bool = False) -> str:
    return f'''\
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from unittest.mock import patch

root_dir = Path({str(PROJECT_ROOT)!r})
sys.path.insert(0, str(root_dir))
fixture = Path({str(fixture)!r})
output = Path({str(output)!r})
page_name = {page!r}
frontend = {frontend!r}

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

if frontend == "widgets":
    from presentation.qt.main_window import MainWindow, build_application
    from PySide6.QtWidgets import QMessageBox
    app = build_application([], paths=paths)
    window = MainWindow(paths=paths)
    window._confirm_exit = lambda: True
    window._apply_page_animations(False)
    window.resize(*{WINDOW_SIZE!r})
    window.show()
    app.processEvents()
    window.connection_page.discovery_panel.scanner_factory = fixed_scanner_factory
    window.measurement_workspace.set_animations_enabled(False)
    for view in window.pages.values():
        disable = getattr(view, "set_animations_enabled", None)
        if callable(disable):
            disable(False)
    window.resize(*{WINDOW_SIZE!r})
    app.processEvents()
else:
    from presentation.qt.quick.configuration_window import build_configuration_window
    from tests.support.quick_controls import quick_control
    app = QGuiApplication([])
    app.setApplicationName("PA自动测试系统")
    app.setApplicationVersion("1.0")
    app.setOrganizationName("PA Test Lab")
    engine, window, wizard = build_configuration_window(
        paths=paths, scanner_factory=fixed_scanner_factory,
    )
    # Capture a settled static state on both sides.  Keep the production motion
    # toggle visible in the image, but do not sample an arbitrary animation frame.
    wizard.motionEnabled = False
    window.resize(*{WINDOW_SIZE!r})
    window.show()
    app.processEvents()

QCursor.setPos(window.screen().availableGeometry().bottomRight())

def pump(count=20):
    for _ in range(count):
        app.processEvents()

def settle_qml_transition():
    # pageChanged schedules the transition with Qt.callLater, so deliver that
    # callback before testing the overlay's running state.
    pump()
    overlay = quick_control(window, "wizardCardTransition")
    deadline = monotonic() + 5
    while overlay.property("running") and monotonic() < deadline:
        QTest.qWait(20)
    if overlay.isVisible():
        raise RuntimeError(f"Wizard transition still visible on {{wizard.page}}")

def capture(name):
    if frontend == "qml":
        pump()
        overlay = quick_control(window, "wizardCardTransition")
        if overlay.property("running") or overlay.isVisible():
            raise RuntimeError("QML wizard transition is still active")
    QTest.qWait(360 if stage else 80)
    image = window.grabWindow() if frontend == "qml" else window.grab()
    target = output / f"{{name}}-{{frontend}}.png"
    if tuple(window.size().toTuple()) != {WINDOW_SIZE!r} or image.isNull():
        raise RuntimeError(f"Invalid capture geometry: {{window.size()}} {{image.size()}}")
    if not image.save(str(target)):
        raise RuntimeError(f"Screenshot failed: {{target}} {{image.size()}}")
    if frontend == "widgets":
        if page_name == "discovery":
            panel = window.connection_page.discovery_panel
            page_state = {{
                "cards": [{{"code": card.data.code, "checkable": card.checkable,
                           "selected": card.is_checked()}} for card in panel.cards()],
                "selected_count": sum(card.is_checked() for card in panel.cards()),
                "scanning": panel.worker is not None,
            }}
        elif page_name == "rack":
            page_state = {{"slots": window.rack_page.slot_assignments()}}
        elif page_name == "power":
            page_state = {{"supplies": {{supply: {{channel: card.channel_mode(channel)
                for channel in ("CH1", "CH2")}} for supply, card in
                ((item.supply_id, window.power_page.card_wall.supply_card(item.supply_id))
                 for item in window.power_page.card_wall.cards())}}}}
        elif page_name == "test_configuration":
            card = window.power_page.card_wall.supply_card("DP8B1519")
            page_state = {{"driver_mode": window.test_config_page.driver_mode_requested(),
                           "dut_channel": card.channel_mode("CH2")}}
        elif page_name == "history":
            page_state = {{"mock": window.coordinator.is_mock_mode(),
                           "simulated_run": window.coordinator.is_simulated_run_active(),
                           "busy": window.coordinator.controller.is_busy,
                           "history_loaded": window.visualization_page.history.loaded is not None}}
        else:
            page_state = {{"mock": window.coordinator.is_mock_mode(),
                           "simulated_run": window.coordinator.is_simulated_run_active(),
                           "busy": window.coordinator.controller.is_busy}}
    else:
        if page_name == "discovery":
            page_state = {{"cards": [{{"code": row[1], "checkable": row[7],
                                       "selected": row[8]}} for row in wizard.discovery._rows],
                           "selected_count": len(wizard.discovery.selectedCards),
                           "scanning": wizard.discovery.worker is not None}}
        elif page_name == "rack":
            page_state = {{"slots": wizard.rack.slots()}}
        elif page_name == "power":
            page_state = {{"supplies": {{supply: {{channel: device["channels"][channel]["mode"]
                for channel in ("CH1", "CH2")}} for supply, device in
                wizard.power.devices.items()}}}}
        elif page_name == "test_configuration":
            page_state = {{"driver_mode": wizard.test.driver_mode_requested(),
                           "dut_channel": wizard.power.devices["DP8B1519"]["channels"]["CH2"]["mode"]}}
        elif page_name == "history":
            page_state = {{"mock": wizard.coordinator.is_mock_mode(),
                           "simulated_run": wizard.coordinator.is_simulated_run_active(),
                           "busy": wizard.coordinator.controller.is_busy,
                           "history_loaded": wizard.workspace.history.history.loaded is not None}}
        else:
            page_state = {{"mock": wizard.coordinator.is_mock_mode(),
                           "simulated_run": wizard.coordinator.is_simulated_run_active(),
                           "busy": wizard.coordinator.controller.is_busy}}
    metadata = {{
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
        "motionEnabled": wizard.motionEnabled if frontend == "qml" else False,
        "pageState": page_state,
    }}
    if page_name == "discovery":
        expected_codes = ["5462", "DP8B1519", "DP8B0885", "QZNI0866", "MY51234567"]
        actual_codes = [card["code"] for card in page_state["cards"]]
        if actual_codes != expected_codes or page_state["selected_count"] != 4 or page_state["scanning"]:
            raise RuntimeError(f"Unexpected discovery state: {{page_state}}")
    elif page_name == "rack":
        if page_state["slots"] != {{"DP8B1519": 0, "DP8B0885": 1}}:
            raise RuntimeError(f"Unexpected rack state: {{page_state}}")
    elif page_name == "power":
        expected_modes = {{supply: {{"CH1": "off", "CH2": "off"}}
                          for supply in ("DP8B1519", "DP8B0885")}}
        if page_state["supplies"] != expected_modes:
            raise RuntimeError(f"Unexpected power state: {{page_state}}")
    elif page_name == "test_configuration":
        if page_state != {{"driver_mode": True, "dut_channel": "dut"}}:
            raise RuntimeError(f"Unexpected test-configuration state: {{page_state}}")
    elif stage:
        if page_state["mock"] is not True or page_state["simulated_run"] is not True or page_state["busy"] is not False:
            raise RuntimeError(f"Unexpected simulated workbench state: {{page_state}}")
        if page_name == "history" and page_state["history_loaded"] is not False:
            raise RuntimeError(f"History fixture unexpectedly has a loaded result: {{page_state}}")
    return metadata

def run_discovery(driver_enabled=True):
    if frontend == "widgets":
        window._enter_test_mode(driver_enabled)
        panel = window.connection_page.discovery_panel
        panel.request_scan()
        worker = panel.worker
        if worker is None or not worker.wait(5000):
            raise RuntimeError("Simulated Widgets discovery did not finish")
        pump(30)
        panel.wait_stack.finish_cycle()
        if panel.deal_animation.is_running():
            panel.deal_animation.finish()
        pump(10)
        window.connection_page.request_select_all()
        if len([card for card in panel.cards() if card.is_checked()]) != 4:
            raise RuntimeError(f"No selectable fixture devices: {{panel.status_label.text()}}")
    else:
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
    if frontend == "widgets":
        window.connection_page.request_next()
        if window.view_stack.currentWidget() is not window.rack_page:
            raise RuntimeError("Widgets refused fixture selection")
        window.rack_page.finish_transition()
    else:
        wizard.discovery.request("apply")
        if wizard.page != "rack":
            raise RuntimeError(f"Could not apply QML discovery (page={{wizard.page}})")
        settle_qml_transition()
    pump(10)

def set_slots():
    assignments = {{"DP8B1519": 0, "DP8B0885": 1}}
    if frontend == "widgets":
        window.rack_page.set_slot_assignments(assignments)
        actual = window.rack_page.slot_assignments()
    else:
        for supply, index in assignments.items():
            wizard.rack.place(supply, index)
        actual = wizard.rack.slots()
    if actual != assignments:
        raise RuntimeError(f"Unexpected rack slots: {{actual}}")

def open_power():
    if frontend == "widgets":
        window.rack_page.request_next()
        window.rack_page.finish_transition()
        window.power_page.finish_card_morph()
        supplies = window.power_page.power_config_widgets
    else:
        wizard.rack.request("next")
        settle_qml_transition()
        supplies = wizard.power.supplies
    if set(supplies) != {{"DP8B1519", "DP8B0885"}}:
        raise RuntimeError(f"Unexpected power supplies: {{list(supplies)}}")
    pump(10)

def set_dut_channel():
    if frontend == "widgets":
        power = window.power_page
        card = power.card_wall.supply_card("DP8B1519")
        card.set_channel_mode("CH2", "dut", emit=True, animate=False)
    else:
        wizard.power.role("DP8B1519", "CH2", "dut")

def open_test_configuration():
    set_dut_channel()
    if frontend == "widgets":
        window.power_page.next_btn.click()
    else:
        wizard.power.request("next")
    pump(10)

def open_measurement_stage(stage):
    coordinator = window.coordinator if frontend == "widgets" else wizard.coordinator
    snapshot, = coordinator.configuration_snapshots.list()
    if frontend == "widgets":
        with patch("presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
                   return_value=snapshot):
            window.load_configuration_from_welcome()
    else:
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
            candidate, match, **{{**kwargs, "now": fixed_run_time}},
        ),
    ):
        if frontend == "widgets":
            with patch.object(QMessageBox, "warning", side_effect=lambda _, title, message: print(title, message)), \
                 patch.object(QMessageBox, "critical", side_effect=lambda _, title, message: print(title, message)):
                window._finalize_run()
            window.workspace_binding.navigate(stage)
        else:
            wizard.test.request("finalize")
            wizard.workspace.navigate(stage)
    if not coordinator.is_simulated_run_active() or coordinator.controller.is_busy:
        raise RuntimeError("Mock workbench did not reach connected idle state")
    pump(10)

stage = {STAGE_BY_PAGE!r}.get(page_name)
if stage:
    open_measurement_stage(stage)
elif page_name != "welcome":
    run_discovery()
    if page_name != "discovery":
        continue_from_discovery()
        set_slots()
        if page_name != "rack":
            open_power()
            if page_name == "test_configuration":
                open_test_configuration()

if frontend == "widgets":
    outer_pages = {{"welcome": window.welcome_page, "discovery": window.connection_page,
                   "rack": window.rack_page, "power": window.power_page}}
    outer = outer_pages.get(page_name, window.workspace_page)
    if window.view_stack.currentWidget() is not outer or (
        outer is window.workspace_page and window.tab_widget.currentWidget() is not window.pages[stage or page_name]
    ):
        raise RuntimeError(f"Wrong Widgets page for {{page_name}}")
    if page_name == "power" and not window.power_page.intro_visible():
        raise RuntimeError("Widgets power transition did not settle")
else:
    expected = stage or ("test" if page_name == "test_configuration" else page_name)
    if wizard.page != expected:
        raise RuntimeError(f"Wrong QML page for {{page_name}}: {{wizard.page}}")

record = capture(page_name)
if {rack_parity!r}:
    from tools.capture_rack_parity import capture_rack_states
    record["rackParity"] = capture_rack_states(
        frontend, window, None if frontend == "widgets" else wizard, output, pump,
        run_discovery, continue_from_discovery,
    )
if {measurement_parity!r}:
    from tools.capture_measurement_parity import capture_measurement_states
    record["measurementParity"] = capture_measurement_states(
        frontend, window, None if frontend == "widgets" else wizard, stage, output, pump,
    )
if {power_parity!r}:
    from tools.capture_power_parity import capture_power_states
    record["powerParity"] = capture_power_states(
        frontend, window, None if frontend == "widgets" else wizard, output, pump,
        run_discovery, continue_from_discovery,
    )
if {test_configuration_parity!r}:
    from tools.capture_test_configuration_parity import capture_test_configuration_states
    record["testConfigurationParity"] = capture_test_configuration_states(
        frontend, window, None if frontend == "widgets" else wizard, output, pump,
        run_discovery, continue_from_discovery,
    )
if {history_parity!r}:
    from tools.capture_history_parity import capture_history_states
    record["historyParity"] = capture_history_states(
        frontend, window, None if frontend == "widgets" else wizard, output, pump,
        run_discovery, continue_from_discovery,
    )
print(json.dumps(record, ensure_ascii=True))
if frontend == "widgets":
    if not window.close():
        raise RuntimeError("Production Widgets window refused to close")
else:
    # A Mock run owns a simulated port and therefore follows the same confirmation
    # boundary as a live run.  Approve only this isolated capture process; this never
    # reaches real hardware and keeps the production close path under test.
    wizard._close_approved = True
    wizard.close_binding.requestClose()
    wizard._close_approved = False
    pump(10)
    if window.isVisible():
        raise RuntimeError("Production QML window refused to close")
    engine.deleteLater()
pump(5)
'''


def _run_capture(frontend: str, page: str, fixture: Path, output: Path,
                 measurement_parity: bool = False, rack_parity: bool = False,
                 power_parity: bool = False,
                 test_configuration_parity: bool = False,
                 history_parity: bool = False) -> dict:
    environment = dict(os.environ)
    environment["QT_QUICK_BACKEND"] = "software"
    environment["PYTHONIOENCODING"] = "utf-8"
    environment.pop("QT_QPA_PLATFORM", None)
    conda_bin = INTERPRETER.parent / "Library" / "bin"
    environment["PATH"] = os.pathsep.join(
        [str(INTERPRETER.parent), str(conda_bin), environment.get("PATH", "")]
    )
    try:
        # Keep transient Python source out of the repository's architecture scans.
        with TemporaryDirectory(prefix="qml-parity-child-") as temporary:
            script_path = Path(temporary) / f"{frontend}_{page}.py"
            script_path.write_text(
                _child_source(frontend, fixture, page, output, measurement_parity,
                              rack_parity, power_parity, test_configuration_parity,
                              history_parity),
                encoding="utf-8",
            )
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
            f"{frontend}/{page} exceeded the 180-second capture limit:\n"
            f"{stdout}\n{stderr}"
        ) from error
    if completed.returncode:
        raise RuntimeError(
            f"{frontend}/{page} failed (exit {completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise RuntimeError(f"{frontend}/{page} returned no capture metadata:\n{completed.stdout}")
    return json.loads(lines[-1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=output_argument,
                        help="New output directory (default: artifacts/parity/<HEAD>/<run-id>)")
    parser.add_argument("--page", choices=PAGES, action="append")
    parser.add_argument("--measurement-parity", action="store_true",
                        help="Also capture geometry, live data, and transitions for one measurement page")
    parser.add_argument("--rack-parity", action="store_true", help="Capture rack states and synchronized flight frames")
    parser.add_argument("--power-parity", action="store_true",
                        help="Capture power states, critical rectangles and card animation frames")
    parser.add_argument("--test-configuration-parity", action="store_true",
                        help="Capture test-configuration states, rectangles and focus order")
    parser.add_argument("--history-parity", action="store_true",
                        help="Capture history states, rectangles and business facts")
    parser.add_argument("--no-driver", action="store_true", help="Use the direct-drive amplifier fixture")
    args = parser.parse_args(argv)
    if args.rack_parity and args.page != ["rack"]:
        parser.error("--rack-parity requires --page rack")
    if args.power_parity and args.page != ["power"]:
        parser.error("--power-parity requires --page power")
    if args.test_configuration_parity and args.page != ["test_configuration"]:
        parser.error("--test-configuration-parity requires --page test_configuration")
    if args.history_parity and args.page != ["history"]:
        parser.error("--history-parity requires --page history")
    if args.measurement_parity and (not args.page or len(args.page) != 1 or args.page[0] not in (
            "cable_loss", "driver_mapping", "amplifier")):
        parser.error("--measurement-parity requires exactly one measurement --page")
    if args.no_driver and (not args.measurement_parity or args.page != ["amplifier"]):
        parser.error("--no-driver requires --measurement-parity --page amplifier")
    for check in (validate_python_interpreter, python_version_supported):
        valid, detail = check()
        if not valid:
            parser.error(detail)

    current_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    output = args.output or evidence_path(f'parity/{current_commit}')
    if output.exists():
        parser.error(f"Capture directory already exists; choose a new --output: {output}")
    output.mkdir(parents=True)
    selected_pages = tuple(dict.fromkeys(args.page or PAGES))
    records = {}
    try:
        for page in selected_pages:
            for frontend in ("widgets", "qml"):
                with TemporaryDirectory(prefix="fixture-", dir=output) as directory:
                    fixture = Path(directory)
                    _prepare_fixture(fixture, no_driver=args.no_driver)
                    print(f"Capturing {page}/{frontend} ...", flush=True)
                    records[f"{page}.{frontend}"] = _run_capture(
                        frontend, page, fixture, output, args.measurement_parity,
                        args.rack_parity, args.power_parity,
                        args.test_configuration_parity, args.history_parity,
                    )
            widgets, qml = (records[f"{page}.{frontend}"] for frontend in ("widgets", "qml"))
            conditions = ("width", "height", "devicePixelRatio", "logicalDpi", "clientSize",
                          "fontFamilies", "font", "resolvedFont", "qt", "platform",
                          "screenGeometry", "availableGeometry", "windowGeometry",
                          "motionEnabled")
            if any(widgets[key] != qml[key] for key in conditions):
                raise RuntimeError(f"Capture conditions differ for {page}: {widgets} / {qml}")
            if widgets["pageState"] != qml["pageState"]:
                raise RuntimeError(f"Page state differs for {page}: {widgets['pageState']} / {qml['pageState']}")
            if args.measurement_parity:
                from tools.capture_measurement_parity import (
                    VIEW_SEMANTICS_SIGNED_STAGES,
                    compare_measurement_states,
                )
                comparison = compare_measurement_states(widgets, qml)
                (output / "geometry.json").write_text(
                    json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
                )
                # 证据不达标必须以非零退出暴露，避免把 false 的 geometry/business 当成可用基线。
                # 查看语义只在已签收页面上作为门禁；功放页的残留差异登记给 F8（D-217）。
                view_semantics_enforced = page in VIEW_SEMANTICS_SIGNED_STAGES
                failed = (
                    not comparison["statesEqual"]
                    or not comparison["controlStatesEqual"]
                    or not comparison["businessEqual"]
                    or not comparison["readoutFrameConditionsEqual"]
                    or not comparison["readoutFadeEqual"]
                    or (view_semantics_enforced and not comparison["wiringEqual"])
                    or not comparison["revealEqual"]
                    or not comparison["recoveryEqual"]
                    or any(not item["withinTolerance"]
                           for state in comparison["geometry"].values() for item in state.values())
                )
                if failed:
                    offenders = [
                        f"{state}.{key}(Δ{delta})"
                        for state, items in comparison["geometry"].items()
                        for key, item in items.items()
                        if not item["withinTolerance"]
                        for delta in [item["delta"]]
                    ]
                    offenders += [
                        f"{state}.{field}({str(item['widgets'])[:120]!r} vs {str(item['qml'])[:120]!r})"
                        for state, fields in comparison["business"].items()
                        for field, item in fields.items()
                        if not item["equal"]
                        and not (state in comparison["statusMessageExceptions"]
                                 and field == "statusMessages")
                    ]
                    if view_semantics_enforced:
                        offenders += [
                            f"wiring.{field}({str(item['widgets'])[:120]!r} vs {str(item['qml'])[:120]!r})"
                            for field, item in comparison["wiring"].items()
                            if isinstance(item, dict) and "equal" in item and not item["equal"]
                        ]
                    offenders += [
                        flag for flag in ("readoutFadeEqual", "revealEqual", "recoveryEqual")
                        if not comparison[flag]
                    ]
                    offenders += [
                        f"recovery.{state}.{key}(Δ{item['delta']})"
                        for state, items in (comparison["recovery"].get("geometry") or {}).items()
                        for key, item in items.items()
                        if not item["withinTolerance"]
                    ]
                    offenders += [
                        f"recovery.{state}.{field}({str(item['widgets'])[:120]!r} vs "
                        f"{str(item['qml'])[:120]!r})"
                        for state, fields in (comparison["recovery"].get("facts") or {}).items()
                        for field, item in fields.items()
                        if not item["equal"]
                    ]
                    raise RuntimeError(
                        f"Measurement parity failed for {page}: "
                        f"{output / 'geometry.json'}; {', '.join(offenders) or 'flags'}"
                    )
            if args.rack_parity:
                from tools.capture_rack_parity import compare_rack_states
                comparison = compare_rack_states(widgets, qml)
                (output / "geometry.json").write_text(
                    json.dumps(comparison, indent=2) + "\n", encoding="utf-8",
                )
            if args.power_parity:
                from tools.capture_power_parity import compare_power_states
                comparison = compare_power_states(widgets, qml)
                (output / "geometry.json").write_text(
                    json.dumps(comparison, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            if args.test_configuration_parity:
                from tools.capture_test_configuration_parity import (
                    compare_test_configuration_states,
                )
                comparison = compare_test_configuration_states(widgets, qml)
                (output / "geometry.json").write_text(
                    json.dumps(comparison, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            if args.history_parity:
                from tools.capture_history_parity import compare_history_states
                comparison = compare_history_states(widgets, qml)
                (output / "geometry.json").write_text(
                    json.dumps(comparison, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise

    common = {
        "baseline_commit": current_commit,
        "no_driver": args.no_driver,
        "capture_tool": "tools/capture_qml_widget_baseline.py",
        "window_client_size_logical_px": list(WINDOW_SIZE),
        "fixture": "Each capture gets a fresh temporary data root. The tracked config.mock.json and mock_data/ supply the bundled Mock run. The editable draft and simulated registry are derived from config.mock.json with two supplies.",
        "data_state": "Discovery page: four selectable devices selected and one unknown. Rack page: DP8B1519 in slot 0 and DP8B0885 in slot 1. Power page: both supplies and both channels OFF. Test configuration page: driver mode enabled; the preceding flow sets DP8B1519 CH2 to DUT before entering the page. Measurement pages: bundled Mock connected, idle, no measurement results. History page: no loaded result.",
        "hardware": "The scanner is explicitly built in SCAN_MODE_SIMULATED using demo_idn_responses from the temporary fixture registry. No TCP scan, VISA resource, or real instrument connection is used.",
        "production_assembly": "QML side uses the independent Qt Quick production entry (build_configuration_window, launched by launcher.py default and --quick-preview). Widgets baseline side uses the internal MainWindow baseline factory for baseline review and archived-commit reproduction; launcher.py --widgets is retired and returns a nonzero retirement notice.",
        "capture": "Fresh process per capture. Full 1280x820 logical client area via QWidget.grab or QQuickWindow.grabWindow; Qt Quick software rendering on both sides, native Windows platform.",
        "animations": "Static end states; Widgets animations and QML wizard motion are disabled before display. The production motion toggle remains visible. QML wizard transitions are checked for a settled state before each grab.",
        "source_files": {
            "welcome": ["presentation/qt/welcome_page.py", "presentation/qt/quick/welcome.py", "presentation/qt/quick/Welcome.qml"],
            "discovery": ["presentation/qt/instrument_setup_page.py", "presentation/qt/instrument_discovery_panel.py", "presentation/qt/quick/discovery_session.py", "presentation/qt/quick/DeviceDiscovery.qml"],
            "rack": ["presentation/qt/rack_overview_page.py", "presentation/qt/quick/rack_session.py", "presentation/qt/quick/RackOverview.qml"],
            "power": ["presentation/qt/power_configuration_page.py", "presentation/qt/power_card_wall.py", "presentation/qt/quick/power_edit_session.py", "presentation/qt/quick/PowerConfigurationForm.qml"],
            "test_configuration": ["presentation/qt/test_configuration_page.py", "presentation/qt/quick/test_edit_session.py", "presentation/qt/quick/TestConfigurationPage.qml", "presentation/qt/quick/TestConfigurationForm.qml"],
            "cable_loss": ["presentation/qt/cable_loss_page.py", "presentation/qt/quick/measurement_session.py", "presentation/qt/quick/MeasurementWorkspace.qml"],
            "driver_mapping": ["presentation/qt/driver_mapping_page.py", "presentation/qt/quick/measurement_session.py", "presentation/qt/quick/MeasurementWorkspace.qml"],
            "amplifier": ["presentation/qt/amplifier_page.py", "presentation/qt/quick/measurement_session.py", "presentation/qt/quick/MeasurementWorkspace.qml"],
            "history": ["presentation/qt/visualization_page.py", "presentation/qt/quick/history_session.py", "presentation/qt/quick/HistoryWorkspace.qml", "presentation/qt/quick/MeasurementWorkspace.qml"],
        },
        "tests": {
            "welcome": ["tests/ui/test_quick_host.py", "tests/integration/test_main_window_flow.py"],
            "discovery": ["tests/ui/test_quick_discovery_layout.py", "tests/integration/device_discovery/test_discovery_phase.py", "tests/integration/device_discovery/test_panel_presentation.py"],
            "rack": ["tests/integration/test_main_window_flow.py", "tests/integration/test_independent_configuration_wizard.py"],
            "power": ["tests/ui/test_quick_power_card.py", "tests/integration/test_main_window_flow.py", "tests/integration/test_independent_configuration_wizard.py"],
            "test_configuration": ["tests/integration/test_main_window_flow.py", "tests/integration/test_independent_configuration_wizard.py"],
            "cable_loss": ["tests/integration/test_main_window_flow.py", "tests/integration/test_simulated_run_lifecycle.py"],
            "driver_mapping": ["tests/integration/test_main_window_flow.py", "tests/integration/test_simulated_run_lifecycle.py"],
            "amplifier": ["tests/integration/test_main_window_flow.py", "tests/integration/test_simulated_run_lifecycle.py"],
            "history": ["tests/integration/test_run_history_service.py", "tests/integration/test_visualization_export.py"],
        },
        "major_interactions": {
            "welcome": ["Select test mode", "Load a saved configuration"],
            "discovery": ["Edit subnet/mode", "Simulated scan", "Select discovered devices", "Apply selection or return"],
            "rack": ["Place/move power cards in nine slots", "Back/continue"],
            "power": ["Set channel role", "Set voltage/current/protection and order", "Back/continue"],
            "test_configuration": ["Edit frequencies, power plans, DUT/driver parameters", "Save, return, simulate final action"],
            "cable_loss": ["Configure wiring", "Start/stop/load", "Navigate to another stage"],
            "driver_mapping": ["Configure wiring", "Start/stop/load", "Navigate to another stage"],
            "amplifier": ["Configure wiring", "Start/stop/load", "Navigate to another stage"],
            "history": ["Open/filter/load history", "Browse frequencies", "Open report/export"],
        },
        "not_compared": {
            "welcome": ["Button hover fill/foreground animation", "Link/button focus and pressed states"],
            "discovery": ["Wait-stack and dealing animation frames", "Scan failure/cancel, empty result, partial selection", "Tooltips/focus"],
            "rack": ["Enter/exit/deal animation frames", "Empty/partially filled rack", "Interactive drag gesture"],
            "power": ["Card morph and intro animation frames", "Edited numeric values, invalid, disabled and read-only states", "Different layouts with other supply counts"],
            "test_configuration": ["Validation/read-only/finalizing/error states", "Long-form scrolling, edited data"],
            "cable_loss": ["真实屏幕 DPR≠1、其它窗口尺寸与真实 GPU 渲染", "明细入口展开内容与长频点列表滚动", "原生接线对话框外框（F5 已登记）"],
            "driver_mapping": ["Active/waiting/error/completed states", "Calibration source and graph data", "Connection dialogs"],
            "amplifier": ["Active/waiting/error/completed states", "Calibration sources and graph data", "Connection dialogs"],
            "history": ["Non-empty history and plotted data", "Picker/load error/export/report dialogs"],
        },
        "screenshots": records,
        "observed_differences": {
            page: OBSERVED_DIFFERENCES[page] for page in selected_pages
        },
        "next_page": "welcome",
        "baseline_status": "phase_0_baseline_only; no page is marked visually equivalent",
    }
    if args.measurement_parity:
        # 取帧时刻随基线落盘：文本帧与图表帧的渲染条件、切页关键帧的实际采样点
        # 必须能从归档直接复核，而不是只留在本次运行的临时目录里。
        common["measurement_parity"] = {
            key: {
                name: record["measurementParity"][name]
                for name in ("reveal", "readoutFade", "interruptedReveal", "disabledReveal",
                             "wiring", "recovery")
            }
            for key, record in records.items()
        }
    if args.rack_parity:
        common["source_files"]["rack"].extend([
            "presentation/qt/quick/ConfigurationWindow.qml",
            "presentation/qt/quick/WizardCardTransition.qml",
            "presentation/qt/quick/card_paint_types.py",
            "presentation/qt/quick/configuration_window.py",
            "presentation/qt/quick/rack.py",
            "tools/capture_rack_parity.py",
        ])
        common["animations"] = "Static states use disabled motion. Flights are frozen at matching OutCubic progress; end frames show the settled page after skipping the remaining motion."
        common["not_compared"]["rack"] = ["Interactive drag preview pixels"]
        common["observed_differences"]["rack"] = ["QML retains the motion toggle when enabled; minor outline and antialiasing differences remain."]
        common["baseline_status"] = "phase_1_rack_evidence; see the page acceptance record"
        common.pop("next_page")
    if args.power_parity:
        common["source_files"]["power"].extend([
            "presentation/qt/power_card.py",
            "presentation/qt/power_card_paint.py",
            "presentation/qt/power_card_model.py",
            "presentation/qt/power_card_morph.py",
            "presentation/qt/power_card_morph_scene.py",
            "presentation/qt/quick/PowerSupplyCard.qml",
            "presentation/qt/quick/power_form.py",
            "presentation/qt/quick/power_edit_session.py",
            "presentation/qt/quick/card_paint_types.py",
            "tools/capture_power_parity.py",
        ])
        common["tests"]["power"].extend([
            "tests/ui/test_quick_power_calibration_fill.py",
            "tests/integration/test_quick_configuration_wizard.py",
        ])
        common["animations"] = (
            "Static states use disabled motion. Reel (700 ms OutExpo), Cal. (240 ms OutCubic) "
            "and card expand (520 ms InOutCubic) frames are frozen at matching progress values; "
            "the end frame shows the settled page after skipping the remaining motion."
        )
        common["not_compared"]["power"] = [
            "Antialiasing and text-metric pixels on the card face",
            "Edited numeric values, invalid input and disabled-channel states",
            "Layouts with more than two supplies or a non-default rack layout",
        ]
        common["observed_differences"]["power"] = [
            "QML keeps the production motion toggle at the top right; Widgets has no such control.",
        ]
        common["baseline_status"] = "phase_1_power_evidence; see the page acceptance record"
        common.pop("next_page")
    if args.test_configuration_parity:
        common["source_files"]["test_configuration"].extend([
            "presentation/qt/configuration_fields.py",
            "presentation/qt/quick/configuration_form.py",
            "presentation/qt/config_form_adapter.py",
            "presentation/qt/config_form_state.py",
            "presentation/qt/quick/InlineField.qml",
            "presentation/qt/quick/ConfigComboBox.qml",
            "presentation/qt/quick/WizardGroup.qml",
            "tools/capture_test_configuration_parity.py",
        ])
        common["tests"]["test_configuration"].extend([
            "tests/ui/test_config_page.py",
            "tests/ui/test_quick_power_scan_edit.py",
            "tests/integration/test_config_save_roundtrip.py",
        ])
        common["animations"] = (
            "All five states are static; both frontends run with Widgets animations disabled "
            "and QML wizard motion disabled before display."
        )
        common["not_compared"]["test_configuration"] = [
            "Edited numeric values beyond the typed off-grid stop and the read-only freeze",
            "Finalizing, connecting, cleanup-required and recovery states",
            "Long-form scrolling and window widths other than 1280x820 / DPR 1",
        ]
        common["observed_differences"]["test_configuration"] = [
            "QML marks invalid fields with a red border; Widgets only reports validation errors "
            "when the user submits.",
        ]
        common["baseline_status"] = (
            "phase_1_test_configuration_evidence; see the page acceptance record"
        )
        common.pop("next_page")
    if args.history_parity:
        common["source_files"]["history"].extend([
            "presentation/qt/quick/HistoryResults.qml",
            "presentation/qt/quick/HistoryActions.qml",
            "presentation/qt/quick/FrequencyStrip.qml",
            "presentation/qt/quick/PlotFrame.qml",
            "presentation/qt/history_view_model.py",
        ])
        common["tests"]["history"].extend([
            "tests/ui/test_quick_history_results.py",
            "tests/ui/test_quick_history_session.py",
            "tests/ui/test_history_view_model.py",
            "tests/integration/test_independent_configuration_wizard.py",
        ])
        common["capture_helpers"] = ["tools/capture_history_parity.py"]
        common["animations"] = (
            "All four states are static; both entries run with Widgets animations "
            "and QML wizard motion disabled before display."
        )
        common["not_compared"]["history"] = [
            "Native save dialog, report opening and export destination",
            "History picker dialog/flyout pixels beyond the shared HistoryResults.qml",
            "QML-only loaded filename and busy/report hint rows below the control surface",
            "Other sweep lengths, DPR values and window sizes",
        ]
        common["observed_differences"]["history"] = [
            "The Widgets baseline does not render the loaded file name, busy hint or report "
            "missing hint; the QML page keeps those below the control surface so the compared "
            "controls and plot keep the same rectangles.",
        ]
        common["baseline_status"] = "phase_1_history_evidence; see the page acceptance record"
        common.pop("next_page")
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
    if args.history_parity:
        history_helper = PROJECT_ROOT / "tools/capture_history_parity.py"
        source_digests[history_helper.relative_to(PROJECT_ROOT).as_posix()] = (
            hashlib.sha256(history_helper.read_bytes()).hexdigest()
        )
    if args.measurement_parity:
        for path in (PROJECT_ROOT / "presentation/qt/quick").glob("*.qml"):
            source_digests[path.relative_to(PROJECT_ROOT).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        helper = PROJECT_ROOT / "tools/capture_measurement_parity.py"
        source_digests[helper.relative_to(PROJECT_ROOT).as_posix()] = hashlib.sha256(helper.read_bytes()).hexdigest()
    fixture_digests = {}
    for path in (PROJECT_ROOT / "config.mock.json", *(PROJECT_ROOT / "mock_data").rglob("*")):
        if path.is_file():
            fixture_digests[path.relative_to(PROJECT_ROOT).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    reference = records[f"{selected_pages[0]}.widgets"]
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
            "paired_screenshot_count": len(records),
            "all_page_states_equal": True,
            "all_capture_conditions_equal": True,
            "all_frontends_use_static_motion": all(
                not record["motionEnabled"] for record in records.values()
            ),
        },
    })
    (output / "baseline.json").write_text(
        json.dumps(common, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        "# QML / Widgets 逐页视觉基线",
        "",
        f"- 基准提交：`{current_commit}`。",
        f"- 客户区：{WINDOW_SIZE[0]} × {WINDOW_SIZE[1]} 逻辑像素；实际屏幕、DPI、DPR、字体和 Qt 版本见 `baseline.json`。",
        "- 配置：两个生产入口各自使用隔离的 fixture 根；扫描走固定的模拟响应，不使用项目正式数据根、不连接真实仪器。",
        "- 原始截图与 `sha256.json` 保存在本目录。",
        "- `baseline.json` 记录页面源文件、相关测试、主要交互、未对照状态、条件和实际截图/窗口尺寸。",
        "",
        "| 页面 | Widgets | QML | 状态 |",
        "| --- | --- | --- | --- |",
    ]
    for page in selected_pages:
        widgets = records[f"{page}.widgets"]
        qml = records[f"{page}.qml"]
        same = (widgets["width"], widgets["height"]) == (qml["width"], qml["height"])
        lines.append(
            f"| {page} | `{Path(widgets['file']).name}` {widgets['width']}×{widgets['height']} | "
            f"`{Path(qml['file']).name}` {qml['width']}×{qml['height']} | "
            f"{'相同像素尺寸' if same else '尺寸不同，见实际元数据'} |"
        )
    lines.extend([
        "",
        "## 差异与边界",
        "",
        "本文件是采集清单。静态基线只用于阶段 0；逐页差异列在 `baseline.json`，验收顺序见仓库 `docs/QML视觉等价与Widgets退役短路线图.md`。",
        "",
        "## 已观察差异",
        "",
    ])
    for page in selected_pages:
        lines.append(f"- **{page}**：" + "；".join(OBSERVED_DIFFERENCES[page]))
    lines.extend([
        "",
        "首个阶段 1 页面：`welcome`。Widgets 基准按归档提交复现；`launcher.py --widgets` 已退役并返回非零提示。",
        "",
        "## 验证记录",
        "",
        "最终矩阵生成时完成逐页状态与截图条件校验；发布前验证记录见路线图的阶段 0 收尾记录。",
        "测试日志归档于 `C:\\Users\\dell\\OneDrive\\opencode\\phase0-test-staging`，完整命令及统计写在路线图中。",
        "",
        "## 复现",
        "",
        "```powershell",
        f"& '{INTERPRETER}' tools/capture_qml_widget_baseline.py",
        "```",
        "",
    ])
    if args.measurement_parity:
        lines = [
            f"# QML / Widgets measurement parity: {selected_pages[0]}",
            "",
            f"- Base commit: `{current_commit}`.",
            "- Production windows use isolated Mock fixtures and a fixed 1280×820 logical-pixel client area.",
            "- `baseline.json` records capture conditions, source digests, and per-frontend states and frames.",
            "- `geometry.json` records critical rectangles and their per-coordinate logical-pixel deltas.",
            "- `sha256.json` records every PNG produced by this run.",
            "",
        ]
    if args.rack_parity:
        lines = ["# QML / Widgets rack parity", "", "See `geometry.json` and `baseline.json` for measured geometry, states and frame times.", ""]
    if args.power_parity:
        lines = [
            "# QML / Widgets power parity",
            "",
            f"- Base commit: `{current_commit}`.",
            "- Production windows use isolated Mock fixtures and a fixed 1280×820 logical-pixel client area.",
            "- `baseline.json` records capture conditions, source digests, and per-frontend states and frames.",
            "- `geometry.json` records the four state rectangles (empty, bound, direct drive, read-only) and their per-coordinate logical-pixel deltas.",
            "- `sha256.json` records every PNG produced by this run.",
            "",
        ]
    if args.test_configuration_parity:
        lines = [
            "# QML / Widgets test-configuration parity",
            "",
            f"- Base commit: `{current_commit}`.",
            "- Production windows use isolated Mock fixtures and a fixed 1280×820 logical-pixel client area.",
            "- `baseline.json` records capture conditions, source digests, per-state facts and focus order.",
            "- `geometry.json` records the five state rectangles (default, no driver, multi-segment, invalid input, read-only) and their per-coordinate logical-pixel deltas.",
            "- `sha256.json` records every PNG produced by this run.",
            "",
        ]
    if args.history_parity:
        lines = [
            "# QML / Widgets history parity",
            "",
            f"- Base commit: `{current_commit}`.",
            "- Production windows use isolated Mock fixtures and a fixed 1280×820 logical-pixel client area.",
            "- `baseline.json` records capture conditions, source digests and per-state business facts.",
            "- `geometry.json` records the four state rectangles (empty, loaded, busy, report missing) and their per-coordinate logical-pixel deltas.",
            "- `sha256.json` records every PNG produced by this run.",
            "",
        ]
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
