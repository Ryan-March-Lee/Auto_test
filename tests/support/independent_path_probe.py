"""PG-05 D0：独立 QML 路径的宿主依赖门禁契约。

门禁回答三个问题：

1. **模块级导入闭包**：从独立 QML 根（``quick/configuration_window.py``）出发，
   只沿模块级导入能到达哪些 QWidget / QQuickWidget / QuickHost / 页面装配边；
2. **惰性导入登记**：函数内导入不进入静态闭包，但必须登记调用条件；它是否真的
   被独立路径触发，由第 3 条的独立进程判定；
3. **运行时闭包**：在子进程里离屏装配独立窗口，检查 ``sys.modules`` 里实际加载
   的宿主模块。

基线只减不增：新增边必须失败；已删除的边必须在同一步删除对应基线行。基线数据
放在本模块的 ``BASELINE_ROWS`` / ``RUNTIME_BASELINE``（随代码入库），
``test_results/pg05/D0/baseline.json`` 只是同内容的一次性证据副本。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from tests.support.presentation_imports import (
    ROOT,
    module_file,
    module_import_bindings,
    module_level_closure,
)

#: 独立 QML 窗口的生产装配入口；QML 根由它加载。
ENTRY_MODULES = ("presentation.qt.quick.configuration_window",)

#: 直接导入这些绑定即说明该模块是 Widgets/QuickWidgets 宿主。
QT_WIDGET_BINDINGS = frozenset(
    {
        "PySide6.QtWidgets",
        "PySide6.QtQuickWidgets",
        "PyQt5.QtWidgets",
        "PyQt6.QtWidgets",
        "PySide2.QtWidgets",
        "PySide2.QtQuickWidgets",
    }
)

#: QuickHost 模块本身；独立路径导入它就会连带 QQuickWidget。
QUICK_HOST_MODULE = "presentation.qt.quick.host"

#: 页面注册表与窗口装配根；独立路径不得到达页面工厂。
PAGE_ASSEMBLY_MODULES = frozenset(
    {"presentation.qt.pages", "presentation.qt.main_window"}
)

WATCHED_MODULES = QT_WIDGET_BINDINGS | {QUICK_HOST_MODULE} | PAGE_ASSEMBLY_MODULES

#: 允许出现在 ``removal_step`` 的 D 阶段步骤编号（按计划顺序）。
PROGRESSION = (
    "D1",
    "D2a",
    "D2b",
    "D2c",
    "D2d",
    "D2e",
    "D2f",
    "D3",
    "D3b",
    "D4",
    "D5",
    "D6",
    "D7",
)


@dataclass(frozen=True)
class ForbiddenEdge:
    """一条指向宿主/页面装配的导入边。"""

    module: str
    target: str
    symbols: tuple[str, ...]
    kind: str  # "module" | "lazy"
    call_condition: str
    path: str
    lineno: int

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.kind, self.module, self.target, self.call_condition)


@dataclass(frozen=True)
class BaselineRow:
    """D0 基线的一行；``removal_step`` 是删除它的 D 步骤。"""

    module: str
    edge: str
    removal_step: str
    kind: str = "module"
    call_condition: str = "module import"
    symbols: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.kind, self.module, self.edge, self.call_condition)


@dataclass(frozen=True)
class RuntimeRow:
    """独立进程实际加载的宿主模块；同一 D 步骤删除对应行。"""

    module: str
    removal_step: str


# ---------------------------------------------------------------------------
# 静态扫描
# ---------------------------------------------------------------------------


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _direct_bindings(module: str, path: Path) -> list:
    return [
        binding
        for binding in module_import_bindings(_tree(path), module)
        if not binding.function_path
    ]


def widget_host_modules(closure: set[str], root: Path = ROOT) -> set[str]:
    """闭包内直接导入 Widgets 绑定或 QuickHost 的模块，以及页面装配模块。"""
    hosts = {module for module in closure if module in PAGE_ASSEMBLY_MODULES}
    for module in closure:
        path = module_file(module, root)
        if path is None:
            continue
        if any(
            binding.target in QT_WIDGET_BINDINGS or binding.target == QUICK_HOST_MODULE
            for binding in _direct_bindings(module, path)
        ):
            hosts.add(module)
    return hosts


def is_forbidden_target(target: str, hosts: set[str]) -> bool:
    return (
        target in QT_WIDGET_BINDINGS
        or target in hosts
        or target in PAGE_ASSEMBLY_MODULES
    )


def scan(root: Path = ROOT, entries: tuple[str, ...] = ENTRY_MODULES) -> tuple[list[ForbiddenEdge], list[ForbiddenEdge]]:
    """返回 (模块级违规边, 函数内惰性违规边)，已按边键去重。"""
    closure: set[str] = set()
    for entry in entries:
        path = module_file(entry, root)
        if path is None:
            raise FileNotFoundError(f"独立路径入口不存在: {entry}")
        closure |= module_level_closure(path, entry, root)
    hosts = widget_host_modules(closure, root)

    module_edges: dict[tuple, ForbiddenEdge] = {}
    lazy_edges: dict[tuple, ForbiddenEdge] = {}
    for module in sorted(closure):
        path = module_file(module, root)
        if path is None:
            continue
        for binding in module_import_bindings(_tree(path), module):
            if not is_forbidden_target(binding.target, hosts):
                continue
            edge = ForbiddenEdge(
                module=module,
                target=binding.target,
                symbols=binding.symbols,
                kind="lazy" if binding.function_path else "module",
                call_condition="->".join(binding.function_path) if binding.function_path else "module import",
                path=_relative(path, root),
                lineno=binding.lineno,
            )
            bucket = lazy_edges if binding.function_path else module_edges
            bucket.setdefault(edge.key, edge)
    return sorted(module_edges.values(), key=lambda edge: edge.key), sorted(
        lazy_edges.values(), key=lambda edge: edge.key
    )


# ---------------------------------------------------------------------------
# 基线比对
# ---------------------------------------------------------------------------

# 每一行 = 一条当前允许存在、但必须由 ``removal_step`` 删除的违规边。
# 行的键是 (kind, module, edge, call_condition)：行号与符号不参与键，符号只用于
# 说明“这条边带进了什么”。只减不增：新增边失败；边消失后必须删除对应行。
BASELINE_ROWS: tuple[BaselineRow, ...] = (
    BaselineRow(
        "presentation.qt.cable_loss_monitor",
        "PySide6.QtWidgets",
        "D3b",
        symbols=('QFrame', 'QGridLayout', 'QHBoxLayout', 'QLabel', 'QSizePolicy', 'QVBoxLayout', 'QWidget'),
    ),
    BaselineRow(
        "presentation.qt.cable_loss_monitor",
        "presentation.qt.readout_surface",
        "D3b",
        symbols=('paint_readout_surface',),
    ),
    BaselineRow(
        "presentation.qt.cable_loss_projection",
        "presentation.qt.cable_loss_monitor",
        "D3b",
        symbols=('CableLossStats',),
    ),
    BaselineRow(
        "presentation.qt.connection_worker_binding",
        "PySide6.QtWidgets",
        "D7",
        symbols=('QMessageBox',),
    ),
    BaselineRow(
        "presentation.qt.frequency_filmstrip",
        "PySide6.QtWidgets",
        "D4",
        symbols=('QFrame', 'QHBoxLayout', 'QPushButton', 'QScrollArea', 'QSizePolicy', 'QWidget'),
    ),
    BaselineRow(
        "presentation.qt.quick.configuration_window",
        "presentation.qt.connection_worker_binding",
        "D7",
        symbols=('ConnectionWorkerBinding',),
    ),
    BaselineRow(
        "presentation.qt.quick.configuration_window",
        "presentation.qt.quick.snapshot",
        "D2f",
        symbols=('SnapshotList', 'SnapshotName'),
    ),
    BaselineRow(
        "presentation.qt.quick.history_session",
        "presentation.qt.quick.plot",
        "D5",
        symbols=('QuickPlot',),
    ),
    BaselineRow(
        "presentation.qt.quick.history_session",
        "presentation.qt.realtime_plot",
        "D4",
        symbols=('ALL_PANELS', 'CABLE_LOSS_PANELS', 'DRIVER_MAPPING_PANELS', 'compression_target_bands'),
    ),
    BaselineRow(
        "presentation.qt.quick.host",
        "PySide6.QtQuickWidgets",
        "D5",
        symbols=('QQuickWidget',),
    ),
    BaselineRow(
        "presentation.qt.quick.measurement_controls",
        "presentation.qt.quick.host",
        "D2e",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.measurement_session",
        "presentation.qt.pages",
        "D6",
        symbols=('PageControllerBindingMixin',),
    ),
    BaselineRow(
        "presentation.qt.quick.measurement_session",
        "presentation.qt.quick.measurement_controls",
        "D2e",
        symbols=('ControlAdapter',),
    ),
    BaselineRow(
        "presentation.qt.quick.measurement_session",
        "presentation.qt.quick.plot",
        "D5",
        symbols=('QuickPlot',),
    ),
    BaselineRow(
        "presentation.qt.quick.measurement_session",
        "presentation.qt.realtime_plot",
        "D4",
        symbols=('ALL_PANELS', 'CABLE_LOSS_PANELS', 'DRIVER_MAPPING_PANELS', 'compression_target_bands'),
    ),
    BaselineRow(
        "presentation.qt.quick.plot",
        "presentation.qt.quick.host",
        "D5",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.plot",
        "presentation.qt.realtime_plot",
        "D4",
        symbols=('PlotFigure',),
    ),
    BaselineRow(
        "presentation.qt.quick.snapshot",
        "PySide6.QtWidgets",
        "D2f",
        symbols=('QDialog', 'QVBoxLayout'),
    ),
    BaselineRow(
        "presentation.qt.quick.snapshot",
        "presentation.qt.quick.host",
        "D2f",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.stage_rail",
        "PySide6.QtWidgets",
        "D1",
        symbols=('QSizePolicy', 'QWidget'),
    ),
    BaselineRow(
        "presentation.qt.quick.stage_rail",
        "presentation.qt.quick.host",
        "D1",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.stage_result_picker",
        "presentation.qt.quick.host",
        "D2c",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.status_line",
        "PySide6.QtWidgets",
        "D2d",
        symbols=('QFrame', 'QSizePolicy', 'QVBoxLayout'),
    ),
    BaselineRow(
        "presentation.qt.quick.status_line",
        "presentation.qt.quick.host",
        "D2d",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.theme",
        "presentation.qt.scan_card",
        "D7",
        symbols=('BACKDROP_MARGIN_X', 'BACKDROP_MARGIN_Y', 'HOVER_DURATION', 'SCAN_CARD_HEADROOM'),
    ),
    BaselineRow(
        "presentation.qt.quick.wiring",
        "presentation.qt.quick.plot",
        "D5",
        symbols=('FrameProvider',),
    ),
    BaselineRow(
        "presentation.qt.quick.wiring",
        "presentation.qt.quick.wiring_confirmation",
        "D3",
        symbols=('render_wiring',),
    ),
    BaselineRow(
        "presentation.qt.quick.wiring_confirmation",
        "PySide6.QtWidgets",
        "D3",
        symbols=('QDialog', 'QVBoxLayout'),
    ),
    BaselineRow(
        "presentation.qt.quick.wiring_confirmation",
        "presentation.qt.quick.host",
        "D3",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.wiring_confirmation",
        "presentation.qt.quick.plot",
        "D3",
        symbols=('FrameProvider', 'agg_image'),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace",
        "presentation.qt.quick.stage_rail",
        "D1",
        symbols=('StageRailAdapter', 'stage_rail_theme'),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace",
        "presentation.qt.quick.stage_result_picker",
        "D2c",
        symbols=('PickerAdapter',),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace",
        "presentation.qt.quick.status_line",
        "D2d",
        symbols=('StatusAdapter',),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace",
        "presentation.qt.quick.workspace_progress",
        "D2a",
        symbols=('ProgressAdapter',),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace",
        "presentation.qt.quick.workspace_status",
        "D2b",
        symbols=('BadgeAdapter',),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace",
        "presentation.qt.stage_result_selection",
        "D7",
        symbols=('backfill_simulated_calibration', 'load_amplifier_cable_loss', 'load_amplifier_driver_mapping', 'load_cable_loss_result', 'load_driver_mapping_cable_loss'),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace_progress",
        "PySide6.QtWidgets",
        "D2a",
        symbols=('QWidget',),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace_progress",
        "presentation.qt.quick.host",
        "D2a",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.quick.workspace_status",
        "presentation.qt.quick.host",
        "D2b",
        symbols=('QuickHost',),
    ),
    BaselineRow(
        "presentation.qt.readout_surface",
        "PySide6.QtWidgets",
        "D3b",
        symbols=('QWidget',),
    ),
    BaselineRow(
        "presentation.qt.realtime_plot",
        "PySide6.QtWidgets",
        "D4",
        symbols=('QHBoxLayout', 'QLabel', 'QPushButton', 'QScrollArea', 'QVBoxLayout', 'QWidget'),
    ),
    BaselineRow(
        "presentation.qt.realtime_plot",
        "presentation.qt.frequency_filmstrip",
        "D4",
        symbols=('FrequencyFilmstrip',),
    ),
    BaselineRow(
        "presentation.qt.scan_card",
        "PySide6.QtWidgets",
        "D7",
        symbols=('QPushButton', 'QSizePolicy', 'QWidget'),
    ),
    BaselineRow(
        "presentation.qt.stage_result_selection",
        "PySide6.QtWidgets",
        "D7",
        symbols=('QFileDialog', 'QWidget'),
    ),
    BaselineRow(
        "presentation.qt.pages",
        "presentation.qt.quick.plot",
        "D5",
        kind="lazy",
        call_condition="_build_cable_loss_page",
        symbols=('QuickPlotWidget',),
    ),
)

# 独立进程装配窗口后 ``sys.modules`` 里实际出现的宿主模块（含 Qt 绑定名）。
# 与静态基线同一步骤删除：模块不再被独立路径加载时删掉该行。
RUNTIME_BASELINE: tuple[RuntimeRow, ...] = (
    RuntimeRow("PySide6.QtQuickWidgets", "D5"),
    RuntimeRow("PySide6.QtWidgets", "D7"),
    RuntimeRow("presentation.qt.cable_loss_monitor", "D3b"),
    RuntimeRow("presentation.qt.connection_worker_binding", "D7"),
    RuntimeRow("presentation.qt.frequency_filmstrip", "D4"),
    RuntimeRow("presentation.qt.pages", "D6"),
    RuntimeRow("presentation.qt.quick.host", "D5"),
    RuntimeRow("presentation.qt.quick.measurement_controls", "D2e"),
    RuntimeRow("presentation.qt.quick.plot", "D5"),
    RuntimeRow("presentation.qt.quick.snapshot", "D2f"),
    RuntimeRow("presentation.qt.quick.stage_rail", "D1"),
    RuntimeRow("presentation.qt.quick.stage_result_picker", "D2c"),
    RuntimeRow("presentation.qt.quick.status_line", "D2d"),
    RuntimeRow("presentation.qt.quick.wiring_confirmation", "D3"),
    RuntimeRow("presentation.qt.quick.workspace_progress", "D2a"),
    RuntimeRow("presentation.qt.quick.workspace_status", "D2b"),
    RuntimeRow("presentation.qt.readout_surface", "D3b"),
    RuntimeRow("presentation.qt.realtime_plot", "D4"),
    RuntimeRow("presentation.qt.scan_card", "D7"),
    RuntimeRow("presentation.qt.stage_result_selection", "D7"),
)


def gate_failures(
    actual: tuple[list[ForbiddenEdge], list[ForbiddenEdge]] | None = None,
    baseline: tuple[BaselineRow, ...] = BASELINE_ROWS,
) -> list[str]:
    """返回门禁失败信息：新增边（带文件与行号）与失效基线行。"""
    if actual is None:
        actual = scan()
    module_edges, lazy_edges = actual
    actual_keys = {edge.key for edge in module_edges} | {edge.key for edge in lazy_edges}
    declared_keys = {row.key for row in baseline}
    failures = [
        f"{edge.path}:{edge.lineno} 新增违规边 {edge.module} -> {edge.target}"
        f"（{edge.kind}，调用条件 {edge.call_condition}）；"
        "请移除该依赖，或在 D0 基线登记并写明删除它的步骤"
        for edge in (*module_edges, *lazy_edges)
        if edge.key not in declared_keys
    ]
    for row in baseline:
        if row.key not in actual_keys:
            failures.append(
                f"基线行已失效：{row.kind} {row.module} -> {row.edge}"
                f"（登记删除步骤 {row.removal_step}）；边已不存在，请删除该行"
            )
    return failures


def baseline_shape_errors(baseline: tuple[BaselineRow, ...] = BASELINE_ROWS) -> list[str]:
    """基线行必须可机械核对：模块、边、种类、调用条件、移除步骤齐全且不重复。"""
    errors: list[str] = []
    seen: set[tuple[str, str, str, str]] = set()
    for row in baseline:
        if not row.module or not row.edge:
            errors.append(f"基线行缺少模块或边: {row}")
        if row.kind not in {"module", "lazy"}:
            errors.append(f"基线行种类非法: {row}")
        if not row.call_condition:
            errors.append(f"基线行缺少调用条件: {row}")
        if not row.symbols:
            errors.append(f"基线行缺少符号: {row}")
        if row.removal_step not in PROGRESSION:
            errors.append(f"基线行移除步骤非法: {row}")
        if row.key in seen:
            errors.append(f"基线行重复: {row}")
        seen.add(row.key)
    return errors


# ---------------------------------------------------------------------------
# 独立进程运行时探针
# ---------------------------------------------------------------------------


RUNTIME_SCRIPT = r'''
import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")
sys.path.insert(0, sys.argv[1])

from PySide6.QtCore import QEvent, QObject, Property, QCoreApplication
from PySide6.QtGui import QGuiApplication


def main():
    app = QGuiApplication.instance() or QGuiApplication([])

    from presentation.qt.quick.application_window import load_application_window
    from presentation.qt.quick.configuration_window import WIZARD_THEME
    from presentation.qt.quick.welcome import WelcomeBinding
    from presentation.qt.window_close import WindowCloseBinding
    from tests.support.independent_path_probe import classify_loaded_modules

    class Navigation(QObject):
        page = Property(str, lambda self: "welcome", constant=True)
        motionEnabled = Property(bool, lambda self: False, constant=True)
        message = Property(str, lambda self: "", constant=True)
        snapshotPickerOpen = Property(bool, lambda self: False, constant=True)
        snapshotNameOpen = Property(bool, lambda self: False, constant=True)
        closeConfirmationOpen = Property(bool, lambda self: False, constant=True)
        entries = Property("QVariantList", lambda self: [], constant=True)

    nav = Navigation()
    welcome = WelcomeBinding(None, nav)
    close_binding = WindowCloseBinding(lambda: True, nav)
    engine, window = load_application_window({
        "wizard": nav, "welcomeForm": welcome, "tokens": WIZARD_THEME,
        "discoveryForm": nav, "rackForm": nav, "testForm": nav, "powerForm": nav,
        "snapshotForm": nav, "snapshotNameForm": nav,
        "closeBinding": close_binding, "workspaceForm": None,
    })
    for _ in range(10):
        app.processEvents()
    if window is None:
        raise RuntimeError("独立窗口未装配成功")
    print(json.dumps(classify_loaded_modules(tuple(sys.modules)), ensure_ascii=False))
    engine.destroy()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


main()
'''


def classify_loaded_modules(names: tuple[str, ...]) -> dict[str, list[str]]:
    """把 ``sys.modules`` 名字分成「被监视模块」与「实际加载的宿主模块」。"""
    watched = sorted(name for name in names if name in WATCHED_MODULES)
    hosts: list[str] = []
    for name in names:
        if name in WATCHED_MODULES or not name.startswith("presentation."):
            continue
        path = module_file(name)
        if path is None:
            continue
        try:
            tree = _tree(path)
        except (OSError, SyntaxError):
            continue
        if any(
            binding.target in QT_WIDGET_BINDINGS or binding.target == QUICK_HOST_MODULE
            for binding in module_import_bindings(tree, name)
            if not binding.function_path
        ):
            hosts.append(name)
    return {"watch": watched, "hosts": sorted(hosts)}


def runtime_forbidden_modules(timeout: int = 180) -> tuple[str, ...]:
    """在独立子进程装配窗口，返回实际加载的宿主模块（含绑定名）。"""
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env.setdefault("QT_QUICK_BACKEND", "software")
    completed = subprocess.run(
        [sys.executable, "-c", RUNTIME_SCRIPT, str(ROOT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "独立进程装配失败：\n" + (completed.stdout + completed.stderr)
        )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("独立进程没有输出模块清单")
    payload = json.loads(lines[-1])
    return tuple(sorted(set(payload["watch"]) | set(payload["hosts"])))


def runtime_failures(
    actual: tuple[str, ...] | None = None,
    baseline: tuple[RuntimeRow, ...] = RUNTIME_BASELINE,
) -> list[str]:
    """运行时只减不增：新增加载的宿主模块失败，失效基线行也要删除。"""
    if actual is None:
        actual = runtime_forbidden_modules()
    declared = {row.module for row in baseline}
    actual_names = set(actual)
    failures = [
        f"独立进程实际加载了未登记宿主模块: {name}；"
        "请移除该依赖，或登记到 RUNTIME_BASELINE 并写明删除它的步骤"
        for name in sorted(actual_names - declared)
    ]
    failures.extend(
        f"运行时基线行已失效：{row.module}（登记删除步骤 {row.removal_step}）；"
        "独立进程已不再加载它，请删除该行"
        for row in baseline
        if row.module not in actual_names
    )
    return failures


def baseline_document() -> dict[str, object]:
    """``test_results/pg05/D0/baseline.json`` 的内容；与代码内基线同源。"""
    return {
        "entry": list(ENTRY_MODULES),
        "watched": sorted(WATCHED_MODULES),
        "rows": [asdict(row) for row in BASELINE_ROWS],
        "runtime": [asdict(row) for row in RUNTIME_BASELINE],
    }


__all__ = [
    "ENTRY_MODULES",
    "PAGE_ASSEMBLY_MODULES",
    "QT_WIDGET_BINDINGS",
    "QUICK_HOST_MODULE",
    "PROGRESSION",
    "WATCHED_MODULES",
    "BaselineRow",
    "ForbiddenEdge",
    "RuntimeRow",
    "baseline_document",
    "baseline_shape_errors",
    "classify_loaded_modules",
    "gate_failures",
    "is_forbidden_target",
    "runtime_failures",
    "runtime_forbidden_modules",
    "scan",
    "widget_host_modules",
]
