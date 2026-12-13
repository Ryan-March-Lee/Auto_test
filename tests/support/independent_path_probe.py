"""PG-05 D0/D7：独立 QML 路径的宿主依赖门禁契约。

门禁回答三个问题：

1. **模块级导入闭包**：从独立 QML 根（``quick/configuration_window.py``）出发，
   只沿模块级导入能到达哪些 QWidget / QQuickWidget / QuickHost / 页面装配边；
2. **惰性导入登记**：函数内导入不进入静态闭包，但凡是能到达宿主的惰性导入都必须
   登记调用条件与调用点（``LAZY_IMPORT_ROWS``）；它是否真的被独立路径触发，由第 3 条
   的独立进程判定；
3. **运行时闭包**：在子进程里用生产装配 ``build_configuration_window`` 离屏装配独立窗口、
   走一遍配置页导航，检查 ``sys.modules`` 里实际加载的宿主模块。

D7 收口后基线清零：``BASELINE_ROWS`` / ``RUNTIME_BASELINE`` 都是空列表，任何新增的
模块级或运行时宿主依赖都会直接失败。基线只减不增的规则仍然保留：将来若确需登记，
必须写清删除它的 D 步骤。基线数据放在本模块（随代码入库），
``test_results/pg05/D*/baseline.json`` 只是同内容的一次性证据副本。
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


@dataclass(frozen=True)
class LazyImportRow:
    """函数内导入的登记行：调用点、调用条件与宿主可到达性。"""

    module: str
    target: str
    function: str
    call_condition: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.module, self.target, self.function)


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


def _closure(entries: tuple[str, ...], root: Path) -> set[str]:
    closure: set[str] = set()
    for entry in entries:
        path = module_file(entry, root)
        if path is None:
            raise FileNotFoundError(f"独立路径入口不存在: {entry}")
        closure |= module_level_closure(path, entry, root)
    return closure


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


def host_capable_module(module: str, root: Path = ROOT) -> bool:
    """该模块（或其模块级闭包）是否直接导入 Widgets/QuickHost，或是页面装配根。"""
    if module in PAGE_ASSEMBLY_MODULES or module in QT_WIDGET_BINDINGS:
        return True
    if module == QUICK_HOST_MODULE:
        return True
    path = module_file(module, root)
    if path is None:
        return False
    return bool(widget_host_modules(module_level_closure(path, module, root) | {module}, root))


def is_forbidden_target(target: str, hosts: set[str]) -> bool:
    return (
        target in QT_WIDGET_BINDINGS
        or target in hosts
        or target in PAGE_ASSEMBLY_MODULES
    )


def scan(
    root: Path = ROOT,
    entries: tuple[str, ...] = ENTRY_MODULES,
) -> tuple[list[ForbiddenEdge], list[ForbiddenEdge]]:
    """返回 (模块级违规边, 函数内惰性违规边)，已按边键去重。"""
    closure = _closure(entries, root)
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


def lazy_host_imports(
    root: Path = ROOT,
    entries: tuple[str, ...] = ENTRY_MODULES,
) -> list[ForbiddenEdge]:
    """独立路径闭包里所有**能到达宿主**的函数内导入。

    与 :func:`scan` 的区别：这里按“目标模块是否可能到达宿主”判定，而不只看它是否
    已经在模块级闭包里。它给 ``LAZY_IMPORT_ROWS`` 提供逐行核对的实际情况：惰性导入
    不进入静态闭包，但任何一条都可能在实际调用时把宿主拉进来，因此必须登记调用条件。
    """
    closure = _closure(entries, root)
    hits: dict[tuple, ForbiddenEdge] = {}
    for module in sorted(closure):
        path = module_file(module, root)
        if path is None:
            continue
        for binding in module_import_bindings(_tree(path), module):
            if not binding.function_path:
                continue
            if not (
                is_forbidden_target(binding.target, set())
                or host_capable_module(binding.target, root)
            ):
                continue
            edge = ForbiddenEdge(
                module=module,
                target=binding.target,
                symbols=binding.symbols,
                kind="lazy",
                call_condition="->".join(binding.function_path),
                path=_relative(path, root),
                lineno=binding.lineno,
            )
            hits.setdefault(edge.key, edge)
    return sorted(hits.values(), key=lambda edge: edge.key)


# ---------------------------------------------------------------------------
# 基线比对
# ---------------------------------------------------------------------------

# D7 收口：D0 登记的 6 条模块级违规边与 4 条运行时宿主行已全部删除。
# 超出 2 条时按公共规则 §四 需裁决。
# 只减不增：新增边直接失败；确需登记时必须写明删除它的 D 步骤。
BASELINE_ROWS: tuple[BaselineRow, ...] = ()

# 独立进程装配窗口后 ``sys.modules`` 里实际出现的宿主模块（含 Qt 绑定名）。
# D7 收口后独立生产路径不再加载任何宿主；同样只减不增。
RUNTIME_BASELINE: tuple[RuntimeRow, ...] = ()

# 函数内惰性导入登记表：这些导入不进入模块级闭包，但目标模块能到达宿主。
# ``call_condition`` 说明独立路径何时会真的触发它；QML 生产路径不得满足该条件。
# 逐行核对方式：``lazy_import_failures()`` 依据 AST 检查导入确实位于 ``function`` 里，
# 且闭包内没有未登记的其他惰性宿主导入。
LAZY_IMPORT_ROWS: tuple[LazyImportRow, ...] = (
    LazyImportRow(
        "presentation.qt.archival_page",
        "presentation.qt.archival_banner",
        "_build_archival_banner",
        "只在 Widgets 测量页（线损/驱动映射/功放）构造归档失败提示条时调用；"
        "QML 会话只消费归档快照，不构建提示条，因此独立路径不触发",
    ),
    LazyImportRow(
        "presentation.qt.stage_result_loading",
        "presentation.qt.stage_result_selection",
        "_select_result",
        "只在调用方没有带路径、需要弹出 Widgets 原生 QFileDialog 时调用；"
        "独立 QML 路径总带 QML 选择器给出的路径（取消时为空串），因此不触发",
    ),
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


def lazy_registry_shape_errors(
    registry: tuple[LazyImportRow, ...] = LAZY_IMPORT_ROWS,
) -> list[str]:
    """登记行必须能逐行核对：模块、目标、调用点函数与调用条件都非空且不重复。"""
    errors: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for row in registry:
        if not row.module or not row.target:
            errors.append(f"惰性导入登记行缺少模块或目标: {row}")
        if not row.function:
            errors.append(f"惰性导入登记行缺少调用点函数: {row}")
        if not row.call_condition:
            errors.append(f"惰性导入登记行缺少调用条件: {row}")
        if row.key in seen:
            errors.append(f"惰性导入登记行重复: {row}")
        seen.add(row.key)
    return errors


def lazy_import_failures(
    actual: list[ForbiddenEdge] | None = None,
    registry: tuple[LazyImportRow, ...] = LAZY_IMPORT_ROWS,
) -> list[str]:
    """逐行核对惰性导入登记：未登记的实际导入与失效的登记行都算失败。"""
    if actual is None:
        actual = lazy_host_imports()
    actual_keys = {edge.key[1:] for edge in actual}
    declared_keys = {row.key for row in registry}
    failures = [
        f"{edge.path}:{edge.lineno} 未登记的惰性宿主导入 {edge.module} -> {edge.target}"
        f"（调用条件 {edge.call_condition}）；请在 LAZY_IMPORT_ROWS 登记调用条件，"
        "或改写为不导入宿主的实现"
        for edge in actual
        if edge.key[1:] not in declared_keys
    ]
    failures.extend(
        f"惰性导入登记行已失效：{row.module} -> {row.target}（{row.function}）；"
        "源码里已经没有这条函数内导入，请删除该行或更新调用点"
        for row in registry
        if row.key not in actual_keys
    )
    return failures


# ---------------------------------------------------------------------------
# 独立进程运行时探针
# ---------------------------------------------------------------------------


RUNTIME_SCRIPT = r'''
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")
sys.path.insert(0, sys.argv[1])

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QGuiApplication


def main():
    app = QGuiApplication.instance() or QGuiApplication([])

    from infrastructure.filesystem.paths import PathService
    from presentation.qt.quick.configuration_window import build_configuration_window
    from tests.support.gui_contract_doubles import fully_valid_gui_config
    from tests.support.independent_path_probe import classify_loaded_modules

    with tempfile.TemporaryDirectory() as temporary:
        paths = PathService(Path(temporary))
        shutil.copy2(Path(sys.argv[1]) / "config.mock.json", paths.project_root)
        paths.config_file.write_text(
            json.dumps(fully_valid_gui_config()), encoding="utf-8"
        )
        # 生产装配：真实 coordinator、真实 QML 窗口与全部页面形式（不是 stub 表单）。
        # 扫描器工厂只为“用户点查找设备”预留；探针不触发设备发现。
        engine, window, wizard = build_configuration_window(
            paths=paths, scanner_factory=lambda *args, **kwargs: None
        )
        for _ in range(10):
            app.processEvents()
        # 配置页导航：与 QML 控件同一入口（pageLeaving/pageChanged 的惰性导入都在这里触发）。
        for page in ("discovery", "rack", "test", "power", "welcome"):
            wizard.show_page(page)
            for _ in range(3):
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
    """在独立子进程真实装配窗口，返回实际加载的宿主模块（含绑定名）。"""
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
    """``test_results/pg05/D7/baseline.json`` 的内容；与代码内基线同源。"""
    return {
        "entry": list(ENTRY_MODULES),
        "watched": sorted(WATCHED_MODULES),
        "rows": [asdict(row) for row in BASELINE_ROWS],
        "runtime": [asdict(row) for row in RUNTIME_BASELINE],
        "lazy": [asdict(row) for row in LAZY_IMPORT_ROWS],
        "counts": {
            "static": len(BASELINE_ROWS),
            "runtime": len(RUNTIME_BASELINE),
            "lazy": len(LAZY_IMPORT_ROWS),
        },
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
    "LazyImportRow",
    "RuntimeRow",
    "baseline_document",
    "baseline_shape_errors",
    "classify_loaded_modules",
    "gate_failures",
    "host_capable_module",
    "is_forbidden_target",
    "lazy_host_imports",
    "lazy_import_failures",
    "lazy_registry_shape_errors",
    "runtime_failures",
    "runtime_forbidden_modules",
    "scan",
    "widget_host_modules",
]
