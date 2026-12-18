"""表现层导入闭包：把 ``presentation`` 包内的导入边解析成完整模块名。

Qt Quick 适配、不依赖 Qt 的共享模型与 QWidget 宿主分处 ``presentation/qt`` 的不同
模块；PG-05 的阶段门禁要回答“从某个入口出发，能否传递到 Widgets 宿主”。这里只做
一件事：把静态导入（绝对、相对、别名、``from 包 import 子模块``）解析成完整点分名，
禁止清单与判定由调用方按自己的口径执行，避免每个步骤各写一套扫描器。

``from presentation.qt import configuration_fields`` 这类写法里，别名可能是模块也可能
是符号，因此同时产出“包本身”与“包 + 别名”两个候选，再由 :func:`module_file` 按
仓库布局过滤：只有真正存在的模块才并入闭包。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class ImportBinding:
    """一条导入边；``function_path`` 为空表示模块级导入。

    ``target`` 是解析后的完整模块名（``from 包 import 子模块`` 同时产出包本身与
    子模块）。``symbols`` 记录该边带入的符号，供门禁判断“只是多导一个名字还是
    新增了一条宿主依赖”。
    """

    target: str
    symbols: tuple[str, ...]
    lineno: int
    function_path: tuple[str, ...] = ()


def _import_owner_chains(tree: ast.AST) -> dict[int, tuple[str, ...]]:
    """返回 {节点 id: 所在函数链}；模块级节点映射为空元组。"""
    owners: dict[int, tuple[str, ...]] = {}

    def walk(node: ast.AST, chain: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, chain + (child.name,))
            else:
                owners[id(child)] = chain
                walk(child, chain)

    walk(tree, ())
    return owners


def module_import_bindings(tree: ast.AST, module: str) -> list[ImportBinding]:
    """列出语法树里的全部导入边（绝对、相对、别名与 ``from 包 import 子模块``）。

    ``module`` 是被扫描文件自己的模块名；相对导入按它推导包名，因此
    ``presentation/qt/quick`` 下的 ``from ..measurement_session import X`` 解析为
    ``presentation.qt.measurement_session``，不会因手工拼接前缀而错位。
    """
    package = module.rsplit(".", 1)[0]
    owners = _import_owner_chains(tree)
    bindings: list[ImportBinding] = []
    for node in ast.walk(tree):
        chain = owners.get(id(node), ())
        if isinstance(node, ast.Import):
            for alias in node.names:
                bindings.append(
                    ImportBinding(
                        alias.name,
                        (alias.asname or alias.name,),
                        node.lineno,
                        chain,
                    )
                )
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
        symbols = tuple(alias.name for alias in node.names)
        if base:
            bindings.append(ImportBinding(base, symbols, node.lineno, chain))
        for alias in node.names:
            target = f"{base}.{alias.name}" if base else alias.name
            bindings.append(ImportBinding(target, (alias.name,), node.lineno, chain))
    return bindings


def import_targets(tree: ast.AST, module: str) -> list[str]:
    """列出语法树中指向 ``presentation`` 的导入候选模块（完整点分名）。"""
    return [
        binding.target
        for binding in module_import_bindings(tree, module)
        if binding.target == "presentation" or binding.target.startswith("presentation.")
    ]


def module_file(module: str, root: Path | None = None) -> Path | None:
    """按仓库布局定位点分模块；类名/符号不是模块，返回 ``None``。"""
    base = (root or ROOT).joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def module_level_closure(
    start_path: Path, start_module: str, root: Path | None = None
) -> set[str]:
    """沿**模块级**导入收集传递闭包，函数内惰性导入不进入闭包。

    惰性导入是否真的到达宿主，由独立进程实际装配时的 ``sys.modules`` 判定；
    静态闭包只回答“导入这个模块时一定会连带加载哪些表现层模块”。
    """
    pending: list[tuple[Path, str]] = [(Path(start_path), start_module)]
    visited: set[str] = set()
    while pending:
        path, module = pending.pop()
        if module in visited:
            continue
        visited.add(module)
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for binding in module_import_bindings(tree, module):
            if binding.function_path or not binding.target.startswith("presentation."):
                continue
            target_file = module_file(binding.target, root)
            if target_file is not None:
                pending.append((target_file, binding.target))
    return visited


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


__all__ = [
    "ROOT",
    "ImportBinding",
    "import_targets",
    "module_file",
    "module_import_bindings",
    "module_level_closure",
    "presentation_closure",
]
