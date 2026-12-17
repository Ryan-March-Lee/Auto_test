"""Launch the Stage 4 QML display walkthrough with simulated discovery only.

The production Qt Quick entry (``build_configuration_window``) is the sole
window assembly.  This display-acceptance tool walks the independent wizard
through configuration without opening hardware resources; finalization is
blocked so no connection is attempted.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def prepare_display_data(paths):
    """Derive a repeatable registry from the same checked-in mock configuration."""
    from infrastructure.config.config_templates import MOCK_CONFIG_TEMPLATE, load_config_template
    from infrastructure.persistence.instrument_registry import InstrumentRegistry, SCHEMA_VERSION

    template = PROJECT_ROOT / MOCK_CONFIG_TEMPLATE
    bindings = load_config_template(template)["device_bindings"]
    entries = []
    for role in ("signal_generator", "spectrum_analyzer", "power_supply"):
        records = bindings["power_supplies"].values() if role == "power_supply" else (bindings[role],)
        for binding in records:
            address = binding["last_ip"]
            entries.append({
                "vendor": binding["vendor"], "model": binding["model"],
                "full_code": binding["full_code"], "label": binding.get("label", ""),
                "role": role, "status": "online", "current_ip": address,
                "known_ips": [{"ip": address, "idn_port": binding["last_port"],
                               "visa_address": binding["visa_address"]}],
            })
    InstrumentRegistry(paths.instruments_file, {"schema_version": SCHEMA_VERSION, "instruments": entries}).save()
    shutil.copyfile(template, paths.config_file)


def build_display_window(paths):
    """Build the independent QML display window with simulated-only scanning."""
    from application.ports.device_discovery import SCAN_MODE_SIMULATED
    from app.qt_composition import build_device_scanner_factory
    from presentation.qt.quick.configuration_window import build_configuration_window

    simulated_factory = build_device_scanner_factory(paths)

    def scanner_factory(mode):
        if mode != SCAN_MODE_SIMULATED:
            # DiscoverySession turns this into a scan error and restores the page.
            raise ValueError("显示验收只允许模拟数据，请将扫描方式切回模拟数据")
        return simulated_factory(mode)

    engine, window, wizard = build_configuration_window(
        paths=paths, scanner_factory=scanner_factory,
    )
    window.setTitle("阶段四显示验收（模拟数据）")

    def refuse_finalize():
        wizard.add_log_message("显示验收模式禁止连接仪器")

    wizard.finalize = refuse_finalize
    wizard.test.can_finalize = lambda: False
    wizard.test.changed.emit()
    return engine, window, wizard


def main(argv=None) -> int:
    """Open a desktop Qt Quick window backed by a fresh temporary data root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layout", choices=("quick",), default="quick")
    args = parser.parse_args(argv)

    from PySide6.QtGui import QGuiApplication
    from infrastructure.filesystem.paths import PathService
    from presentation.qt.window_geometry import fit_window_to_screen

    with TemporaryDirectory(prefix="stage-four-display-") as temporary_directory:
        paths = PathService(Path(temporary_directory))
        prepare_display_data(paths)
        app = QGuiApplication.instance() or QGuiApplication([])
        app.setApplicationName("PA自动测试系统")
        app.setApplicationVersion("1.0")
        app.setOrganizationName("PA Test Lab")
        engine, window, _wizard = build_display_window(paths)
        try:
            if app.platformName() != "windows":
                parser.error(f"显示验收需要 Windows 桌面 Qt 平台，当前平台为 {app.platformName()}")
            window.show()
            fit_window_to_screen(window)
            screen = window.screen()
            print(f"Qt={app.platformName()} | {screen.name()} | "
                  f"screen={screen.geometry().getRect()} | available={screen.availableGeometry().getRect()} | "
                  f"DPI={screen.logicalDotsPerInchX()}/{screen.logicalDotsPerInchY()} | "
                  f"DPR={screen.devicePixelRatio()} | font={app.font().family()} {app.font().pointSizeF()} | "
                  f"window={window.width()}x{window.height()}", flush=True)
            return app.exec()
        finally:
            engine.destroy()
            logging.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
