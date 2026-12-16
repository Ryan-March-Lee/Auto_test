"""生产包跨层导入的共享 AST 扫描与完整方向矩阵。"""

import ast
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

# 方向 -> (生产包, 禁止依赖的包根)。方向矩阵不允许任何存量违规：
# G2 已删除 P0-1 临时基线，任何新增导入都直接失败。
FORBIDDEN_LAYER_DEPENDENCIES = {
    "application -> app": ("application", frozenset({"app"})),
    "application -> instrument": ("application", frozenset({"instrument"})),
    "instrument -> infrastructure": ("instrument", frozenset({"infrastructure"})),
    "presentation -> app": ("presentation", frozenset({"app"})),
}
WHOLE_MODULE_IMPORT = "<module>"
# 目标模块无法静态确定的动态导入：启动入口白名单与包级矩阵都必须失败。
UNRESOLVED_DYNAMIC_IMPORT = "<dynamic>"

# 启动入口例外不是违规基线：只允许这两个精确文件从唯一组合根模块导入
# 列出的符号。整包/模块导入、通配符、额外符号、其他 app 模块和动态导入
# 均不在此白名单内；判定仍复用覆盖 TYPE_CHECKING、相对和嵌套导入的扫描器。
PRESENTATION_STARTUP_APP_IMPORTS = {
    "presentation/qt/main_window.py": {
        "app.qt_composition": frozenset({
            "build_coordinator_kwargs",
            "build_device_scanner_factory",
            "default_paths",
        }),
    },
    "presentation/qt/quick/configuration_window.py": {
        "app.qt_composition": frozenset({
            "build_coordinator_kwargs",
            "build_device_scanner_factory",
            "build_simulation_history_service_factory",
            "default_paths",
        }),
    },
}


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8-sig"), str(path))


def _module_path(module):
    base = ROOT.joinpath(*module.split("."))
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    package_init = base / "__init__.py"
    return package_init if package_init.is_file() else None


def _forbidden_module(module, forbidden_roots):
    """判断模块是否命中禁止依赖的包根或精确点分前缀。

    ``forbidden_roots`` 既可以只写包根（``"app"``），也可以登记精确的模块前缀
    （``"domain.run"``）；两者都按“相等或点分边界前缀”匹配，避免把
    ``domain.runtime`` 误判成 ``domain.run`` 的子模块。
    """
    return any(
        module == root or module.startswith(root + ".")
        for root in forbidden_roots
    )


def _fast_dynamic_call_name(func):
    """快速识别可对应已知动态导入别名的调用名，避免逐调用 ast.unparse。"""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{func.value.id}.{func.attr}"
    return None


def _dynamic_import_calls(tree):
    """返回 ``{调用节点: 调用类别}``，包括 importlib/builtins 的别名形式。

    类别为 ``import_module`` 或 ``builtin``。只按调用名识别，与 Python 的
    ``__import__`` 和 ``importlib.import_module`` 参数语义分别解析。
    """
    functions = {"__import__": "builtin"}
    candidates = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    functions[
                        f"{alias.asname or 'importlib'}.import_module"
                    ] = "import_module"
                elif alias.name == "importlib.import_module":
                    functions[
                        alias.asname or "importlib.import_module"
                    ] = "import_module"
                elif alias.name == "builtins":
                    functions[
                        f"{alias.asname or 'builtins'}.__import__"
                    ] = "builtin"
                elif alias.name == "builtins.__import__":
                    functions[
                        alias.asname or "builtins.__import__"
                    ] = "builtin"
        elif isinstance(node, ast.ImportFrom):
            if node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        functions[alias.asname or alias.name] = "import_module"
            elif node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        functions[alias.asname or alias.name] = "builtin"
        elif isinstance(node, ast.Call):
            name = _fast_dynamic_call_name(node.func)
            if name is not None:
                candidates.append((node, name))
    return {
        node: functions[name]
        for node, name in candidates
        if name in functions
    }


def _literal_string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _argument(node, index, keyword):
    """按位置或关键字取参数；两者都缺失时返回 None。"""
    if index < len(node.args):
        return node.args[index]
    for item in node.keywords:
        if item.arg == keyword:
            return item.value
    return None


def _resolve_relative(name, package):
    try:
        return resolve_name(name, package)
    except (ImportError, ValueError):
        return None


def _dynamic_import_argument(node, package, kind):
    """解析动态导入的目标模块；非字面量或非法相对导入返回 None。

    ``importlib.import_module`` 的相对名字由 ``package`` 参数决定；``__import__``
    的相对名字由 ``level`` 与调用方 ``__package__`` 决定。两者都不再按源文件所在
    包“猜”目标，避免把 ``package="app"`` 解析成包内同名模块而漏报。
    """
    name = _literal_string(node.args[0]) if node.args else None
    if name is None:
        return None
    if kind == "import_module":
        if not name.startswith("."):
            return name
        package_node = _argument(node, 1, "package")
        package_value = (
            package if package_node is None else _literal_string(package_node)
        )
        if package_value is None:
            return None
        return _resolve_relative(name, package_value)

    # __import__(name, globals=None, locals=None, fromlist=(), level=0)
    level_node = _argument(node, 4, "level")
    if level_node is None:
        level = 0
    elif (
        isinstance(level_node, ast.Constant)
        and isinstance(level_node.value, int)
        and not isinstance(level_node.value, bool)
    ):
        level = level_node.value
    else:
        return None
    if not level:
        # level=0 时前导点是非法名字，不是相对导入。
        return None if name.startswith(".") else name
    if name.startswith("."):
        return None
    globals_node = _argument(node, 1, "globals")
    if globals_node is None:
        package_value = package
    elif isinstance(globals_node, ast.Dict):
        package_value = None
        for key, value in zip(globals_node.keys, globals_node.values):
            if _literal_string(key) == "__package__":
                package_value = _literal_string(value)
                break
    else:
        package_value = None
    if package_value is None:
        return None
    return _resolve_relative("." * level + name, package_value)


def _package_for(source_path):
    return ".".join(source_path.relative_to(ROOT).with_suffix("").parts[:-1])


def _resolve_dynamic_targets(tree, package, dynamic_calls=None):
    """一次性解析动态调用目标；值为 ``None`` 表示目标无法静态确定。"""
    if dynamic_calls is None:
        dynamic_calls = _dynamic_import_calls(tree)
    return {
        node: _dynamic_import_argument(node, package, kind)
        for node, kind in dynamic_calls.items()
    }


def _record_import_node(node, found, package, dynamic_targets):
    def record(module, names=None):
        if names is None:
            found.setdefault(module, set()).add(WHOLE_MODULE_IMPORT)
        elif names:
            found.setdefault(module, set()).update(names)

    if isinstance(node, ast.Import):
        for alias in node.names:
            record(alias.name)
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            try:
                module = resolve_name("." * node.level + (node.module or ""), package)
            except ImportError:
                # 越过包根的相对导入不是合法的跨包依赖；其它导入门禁负责报告它。
                return
        else:
            module = node.module or ""
        # ``from app import cancellation`` 导入的是子模块，而不是 app 包本身。
        module_names = set()
        for alias in node.names:
            candidate = f"{module}.{alias.name}" if module else alias.name
            if _module_path(candidate) is not None:
                record(candidate)
            else:
                module_names.add(alias.name)
        # 常规 ``from app.gui_runtime import X``；星号导入同样按名称记录。
        record(module, module_names)
    elif isinstance(node, ast.Call):
        target = dynamic_targets.get(node)
        if target:
            record(target)


def _collect_imports(tree, package, dynamic_targets):
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) or node in dynamic_targets:
            _record_import_node(node, found, package, dynamic_targets)
    return found


def _filter_forbidden(imports, forbidden_roots):
    return {
        module: set(names)
        for module, names in imports.items()
        if _forbidden_module(module, forbidden_roots)
    }


def dependency_imports_in_tree(
    tree, source_path, forbidden_roots, *, dynamic_calls=None
):
    """返回 ``{目标模块: {导入名称}}``，行号由调用方按 AST 节点附加。

    覆盖模块级、函数内和 ``TYPE_CHECKING`` 中的绝对/相对导入，以及字面量
    ``import_module``/``__import__``。整包导入与 ``from 包 import 子模块``
    使用 ``<module>``；动态导入没有具名符号，同样使用该标记。
    """
    package = _package_for(source_path)
    dynamic_targets = _resolve_dynamic_targets(tree, package, dynamic_calls)
    return _filter_forbidden(
        _collect_imports(tree, package, dynamic_targets), forbidden_roots
    )


def _unallowlisted_startup_app_imports(imports, source_path):
    """移除精确启动白名单符号，保留其余 app 导入供存量扫描和门禁报告。"""
    relative = source_path.relative_to(ROOT).as_posix()
    allowed = PRESENTATION_STARTUP_APP_IMPORTS.get(relative, {})
    remaining = {}
    for module, names in imports.items():
        rejected = names - allowed.get(module, set())
        if rejected:
            remaining[module] = rejected
    return remaining


def presentation_startup_app_import_violations(tree, source_path):
    """返回启动入口白名单不允许的 ``(目标模块, 导入名称)``。

    目标模块无法静态确定的动态导入记为 ``(UNRESOLVED_DYNAMIC_IMPORT, 行号: 表达式)``，
    启动入口不能借它绕过“只允许精确具名导入”的约束。
    """
    package = _package_for(source_path)
    dynamic_targets = _resolve_dynamic_targets(tree, package)
    imports = _filter_forbidden(
        _collect_imports(tree, package, dynamic_targets), frozenset({"app"})
    )
    remaining = _unallowlisted_startup_app_imports(imports, source_path)
    violations = sorted(
        (module, name)
        for module, names in remaining.items()
        for name in names
    )
    violations.extend(
        (UNRESOLVED_DYNAMIC_IMPORT, f"{node.lineno}: {ast.unparse(node)}")
        for node, target in dynamic_targets.items()
        if target is None
    )
    return violations


def dynamic_import_targets(tree, source_path):
    """返回可静态确定的动态导入目标模块名，供旧模块登记表检查。"""
    package = _package_for(source_path)
    return [
        module
        for module in _resolve_dynamic_targets(tree, package).values()
        if module is not None
    ]


def dependency_import_sites(source_path, forbidden_roots):
    """返回 ``(行号, 目标模块, 导入名称)``，用于定位精确导入点。"""
    tree = _tree(source_path)
    package = _package_for(source_path)
    dynamic_targets = _resolve_dynamic_targets(tree, package)
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom, ast.Call)):
            continue
        if isinstance(node, ast.Call) and node not in dynamic_targets:
            continue
        imports = {}
        _record_import_node(node, imports, package, dynamic_targets)
        for module, names in _filter_forbidden(imports, forbidden_roots).items():
            sites.extend((node.lineno, module, name) for name in sorted(names))
    return sorted(sites)


def dynamic_import_violations_in_tree(tree, source_path):
    """返回目标模块无法静态确定的动态导入 ``(行号, 表达式)``。"""
    package = _package_for(source_path)
    return [
        (node.lineno, ast.unparse(node))
        for node, target in _resolve_dynamic_targets(tree, package).items()
        if target is None
    ]


def current_dynamic_import_violations():
    """返回四类受约束包中目标模块无法静态确定的动态导入。"""
    violations = []
    packages = {package for package, _roots in FORBIDDEN_LAYER_DEPENDENCIES.values()}
    for package in sorted(packages):
        for path in sorted((ROOT / package).rglob("*.py")):
            for line, expression in dynamic_import_violations_in_tree(_tree(path), path):
                violations.append(
                    f"{path.relative_to(ROOT).as_posix()}:{line}: {expression}"
                )
    return violations


def current_dependency_violations():
    """扫描四类禁止方向，返回 ``方向 -> 文件 -> 模块 -> 名称集合``。

    G2 的完整包级矩阵：结果必须为每个方向都空的字典。合法 Qt 启动组合根
    导入由独立白名单约束，不计作违规。
    """
    violations = {direction: {} for direction in FORBIDDEN_LAYER_DEPENDENCIES}
    directions_by_package = {}
    for direction, (package, forbidden_roots) in FORBIDDEN_LAYER_DEPENDENCIES.items():
        directions_by_package.setdefault(package, []).append(
            (direction, forbidden_roots)
        )
    for package, directions in directions_by_package.items():
        for path in sorted((ROOT / package).rglob("*.py")):
            package_name = _package_for(path)
            tree = _tree(path)
            dynamic_targets = _resolve_dynamic_targets(tree, package_name)
            all_imports = _collect_imports(tree, package_name, dynamic_targets)
            relative = path.relative_to(ROOT).as_posix()
            for direction, forbidden_roots in directions:
                imports = _filter_forbidden(all_imports, forbidden_roots)
                if direction == "presentation -> app":
                    imports = _unallowlisted_startup_app_imports(imports, path)
                if imports:
                    violations[direction][relative] = imports
    return violations
