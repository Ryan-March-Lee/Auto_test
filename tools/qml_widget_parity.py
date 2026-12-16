"""逐页对照静态版式：并排截图 + 关键几何量取（历史基线复现工具）。

Widgets 侧仅复用保留的内部基准工厂（``MainWindow`` / 旧页面），用于按归档提交
复现历史基线；QML 侧复用组件与适配器。当前生产入口是 ``launcher.py`` 默认入口
或 ``--quick-preview`` 的独立 Qt Quick 窗口；``launcher.py --widgets`` 已退役。

用法::

    & "D:\\Anaconda\\envs\\Auto_test\\python.exe" tools/qml_widget_parity.py
    & "D:\\Anaconda\\envs\\Auto_test\\python.exe" tools/qml_widget_parity.py --page welcome --measure

每个页面各截两张（``<page>-widgets.png`` / ``<page>-qml.png``），写到
``artifacts/parity/<运行编号>/``（该目录已被 ``.gitignore`` 忽略）。``--measure`` 同时把
Widgets 与 QML 的关键控件矩形打印出来，便于逐项核对版式是否同一套坐标。

脚本只做“并排呈现”与量取，不做像素判定：差异由人对照，或由后续的像素比对把一个页面
的容差固定下来。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import evidence_path, output_argument

#: 截图要看出真实字体，因此不强制 ``offscreen``（那里没有系统中文字体，会画成方块）。
#: 需要离屏时由调用方自己设置 ``QT_QPA_PLATFORM``。
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 820


def _application():
    from presentation.qt.main_window import build_application

    return build_application([])


def _pump(app, times=30):
    for _ in range(times):
        app.processEvents()


def _save(widget, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    widget.grab().save(str(path))


def _scene_rect(item):
    """QQuickItem 在场景里的矩形（QML 一侧）。"""
    from PySide6.QtCore import QPointF

    point = item.mapToScene(QPointF(0.0, 0.0))
    return [round(point.x(), 1), round(point.y(), 1),
            round(item.width(), 1), round(item.height(), 1)]


def _page_rect(widget):
    """QWidget 相对所在窗口的矩形：与 QQuickItem 的场景坐标同口径。"""
    from PySide6.QtCore import QPoint

    window = widget.window()
    point = widget.mapTo(window, QPoint(0, 0))
    return [point.x(), point.y(), widget.width(), widget.height()]


# ---- 欢迎页 -----------------------------------------------------------------


def welcome_widgets(app):
    from presentation.qt.welcome_page import WelcomePage

    page = WelcomePage()
    page.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
    page.show()
    _pump(app)
    return page


def welcome_qml(app):
    from presentation.qt.quick.host import QuickHost
    from presentation.qt.quick.welcome import WelcomeBinding

    host = QuickHost()
    host.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
    host.load_component("Welcome.qml", {"form": WelcomeBinding(None, host)})
    host.show()
    _pump(app)
    return host


def welcome_measure(widgets, qml):
    from tests.support.quick_controls import quick_control

    widgets_data = {
        "scale": round(widgets._scale, 3),
        "title": _page_rect(widgets._title),
        "subtitle": _page_rect(widgets._subtitle),
        "buttons": [_page_rect(button) for button in widgets._buttons],
        "load": _page_rect(widgets._load_link),
    }
    qml_data = {
        "scale": round(qml.rootObject().property("layoutScale"), 3),
        "title": _scene_rect(quick_control(qml, "welcomeTitle")),
        "subtitle": _scene_rect(quick_control(qml, "welcomeSubtitle")),
        "buttons": [_scene_rect(quick_control(qml, name)) for name in
                    ("welcomeWithoutDriver", "welcomeWithDriver")],
        "load": _scene_rect(quick_control(qml, "welcomeLoadSnapshot")),
    }
    return {"widgets": widgets_data, "qml": qml_data}


# ---- 仪表配置页 -------------------------------------------------------------


DISCOVERY_CONFIG = {
    "test_frequencies": [1.0],
    "instruments": {"power_supplies": {}},
}


def _discovery_page():
    from presentation.qt.configuration_session import ConfigurationSession
    from presentation.qt.instrument_setup_page import InstrumentSetupPage
    from presentation.qt.test_configuration_page import TestConfigurationPage

    config_page = TestConfigurationPage(dict(DISCOVERY_CONFIG))
    session = ConfigurationSession(config_page)
    setup = InstrumentSetupPage(session, scanner_factory=lambda mode: None)
    setup.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
    setup.show()
    setup.enter()
    return config_page, setup


def discovery_widgets(app):
    page, setup = _discovery_page()
    _pump(app)
    return page, setup


def discovery_qml(app):
    from presentation.qt.quick.configuration_form import mount_form
    from presentation.qt.quick.discovery import DiscoveryBinding

    page, setup = _discovery_page()
    host, _binding = mount_form(setup, "DeviceDiscovery.qml", DiscoveryBinding)
    setup.overlay_host.hide()
    setup.layout().addWidget(host, 1)
    _pump(app)
    return page, setup


def discovery_measure(widgets, qml):
    from tests.support.quick_controls import quick_control

    _page, setup = widgets
    panel = setup.discovery_panel
    widgets_data = {
        "title": _page_rect(setup.title_label),
        "scanHeader": _page_rect(panel.scan_header),
        "subnet": _page_rect(panel.subnet_edit),
        "mode": _page_rect(panel.mode_combo),
        "hint": _page_rect(panel.mode_hint),
        "welcomeLink": _page_rect(setup.return_welcome_btn),
        "results": _page_rect(panel.results_box),
        "centre": _page_rect(panel.centre_area),
        "scanCard": _page_rect(panel.scan_btn),
        "status": _page_rect(panel.status_label),
        "actions": _page_rect(panel.actions_row),
    }
    _page, qml_setup = qml
    host = qml_setup.layout().itemAt(1).widget()
    qml_data = {}
    for name in ("scanSubnetInput", "scanMode", "discoveryWelcome",
                 "discoveryResultsBox", "discoveryStatus", "discoveryActionsRow",
                 "discoveryScan"):
        try:
            qml_data[name] = _scene_rect(quick_control(host, name))
        except AssertionError:
            qml_data[name] = None
    return {"widgets": widgets_data, "qml": qml_data}


PAGES = {
    "welcome": (welcome_widgets, welcome_qml, welcome_measure),
    "discovery": (discovery_widgets, discovery_qml, discovery_measure),
}


def _target(value):
    return value[-1] if isinstance(value, tuple) else value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", choices=tuple(PAGES), default=None)
    parser.add_argument("--measure", action="store_true", help="同时打印两个入口的控件矩形")
    parser.add_argument("--output", type=output_argument)
    args = parser.parse_args(argv)
    args.output = args.output or evidence_path('parity')
    if args.output.exists():
        parser.error(f"--output 必须是新目录: {args.output}")
    args.output.mkdir(parents=True)

    app = _application()
    for name in ([args.page] if args.page else list(PAGES)):
        widgets_factory, qml_factory, measure = PAGES[name]
        widgets = widgets_factory(app)
        qml = qml_factory(app)
        _save(_target(widgets), args.output / f"{name}-widgets.png")
        _save(_target(qml), args.output / f"{name}-qml.png")
        print(f"{name}: {args.output / f'{name}-widgets.png'}")
        print(f"{name}: {args.output / f'{name}-qml.png'}")
        if args.measure:
            print(json.dumps(measure(widgets, qml), ensure_ascii=False, indent=2))
        _target(widgets).close()
        _target(qml).close()
        _pump(app, 5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
