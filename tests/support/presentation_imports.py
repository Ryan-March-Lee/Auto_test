"""表现层导入闭包：把 ``presentation`` 包内的导入边解析成完整模块名。

Qt Quick 适配、不依赖 Qt 的共享模型与 QWidget 宿主分处 ``presentation/qt`` 的不同
模块；PG-05 的阶段门禁要回答“从某个入口出发，能否传递到 Widgets 宿主”。这里只做
一件事：把静态导入（绝对、相对、别名、``from 包 import 子模块``）解析成完整点分名，
禁止清单与判定由调用方按自己的口径执行，避免每个步骤各写一套扫描器。

``from presentation.qt import config_page_widgets`` 这类写法里，别名可能是模块也可能
是符号，因此同时产出“包本身”与“包 + 别名”两个候选，再由 :func:`module_file` 按
仓库布局过滤：只有真正存在的模块才并入闭包。
"""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def import_targets(tree: ast.AST, module: str) -> list[str]:
    """列出语法树中指向 ``presentation`` 的导入候选模块（完整点分名）。

    ``module`` 是被扫描文件自己的模块名；相对导入按它推导包名，因此
    ``presentation/qt/quick`` 下的 ``from ..pages import X`` 解析为
    ``presentation.qt.pages``，不会因手工拼接前缀而错位。
    """
    package = module.rsplit(".", 1)[0]
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        base = node.module or ""
        if node.level:
            try:
                base = resolve_name("." * node.level + base, package)
            except (ImportError, TypeError, ValueError):
                # 越过包根的相对导入不是合法依赖；其它门禁负责报告。
                continue
        candidates = [base] if base else []
        candidates.extend(
            f"{base}.{alias.name}" if base else alias.name for alias in node.names
        )
        targets.extend(candidates)
    return [
        target
        for target in targets
        if target == "presentation" or target.startswith("presentation.")
    ]


def module_file(module: str) -> Path | None:
    """按仓库布局定位点分模块；类名/符号不是模块，返回 ``None``。"""
    base = ROOT.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def presentation_closure(start_path: Path, start_module: str) -> set[str]:
    """沿 ``presentation`` 内可解析的导入边收集传递闭包。

    包外模块到此为止：闭包回答的是“表现层内部还连到哪些模块”，而不是整个进程的
    依赖图。
    """
    pending: list[tuple[Path, str]] = [(Path(start_path), start_module)]
    visited: set[str] = set()
    while pending:
        path, module = pending.pop()
        if module in visited:
            continue
        visited.add(module)
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for target in import_targets(tree, module):
            if not target.startswith("presentation."):
                continue
            target_file = module_file(target)
            if target_file is not None:
                pending.append((target_file, target))
    return visited


__all__ = ["ROOT", "import_targets", "module_file", "presentation_closure"]
