"""生产包跨层导入的共享 AST 扫描、精确基线与位置报告。"""

import ast
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

# 方向 -> (生产包, 禁止依赖的包根)。基线只允许收缩，不允许新增。
FORBIDDEN_LAYER_DEPENDENCIES = {
    "application -> app": ("application", frozenset({"app"})),
    "application -> instrument": ("application", frozenset({"instrument"})),
    "instrument -> infrastructure": ("instrument", frozenset({"infrastructure"})),
    "presentation -> app": ("presentation", frozenset({"app"})),
}
WHOLE_MODULE_IMPORT = "<module>"

# PG-04 P0-1 临时基线：方向 -> 文件 -> 模块 -> 导入名称。
# 身份不含行号，格式调整不会失效；只允许删除，不允许新增或改名顶替。
# 后续 A/B/C 步骤迁移一类依赖时同步收缩；G2 删除基线并启用完整包级矩阵。
LAYER_DEPENDENCY_IMPORT_BASELINE = {
    "application -> app": {
        "application/dto/measurement_requests.py": {
            "app.cancellation": {"CancellationToken"},
            "app.events": {"EventSink"},
        },
        "application/measurements/amplifier_test.py": {
            "app.cancellation": {"CancellationToken", "MeasurementCancelled"},
        },
        "application/measurements/cable_loss.py": {
            "app.cancellation": {
                "CancellationMode", "CancellationToken", "MeasurementCancelled",
            },
        },
        "application/measurements/cleanup.py": {
            "app.cancellation": {"MeasurementCancelled"},
        },
        "application/measurements/driver_mapping.py": {
            "app.cancellation": {"CancellationToken", "MeasurementCancelled"},
        },
        "application/measurements/services.py": {
            "app.cancellation": {"CancellationToken", "MeasurementCancelled"},
            "app.events": {
                "CheckpointEvent", "EventSink", "MessageEvent", "ProgressEvent",
                "RealtimeDataEvent", "RecoveryProgressEvent", "StoppedEvent",
            },
        },
    },
    "application -> instrument": {
        "application/dto/measurement_requests.py": {
            "instrument.ports": {"MeasurementInstrumentPort"},
        },
        "application/measurements/services.py": {
            "instrument.ports": {
                "DRIVER_POWER_CAPABILITIES", "DUT_POWER_CAPABILITIES",
                "MeasurementInstrumentPort", "PowerRecoveryPort",
                "SIGNAL_MEASUREMENT_CAPABILITIES", "SpectrumRecoveryPort",
                "require_measurement_capabilities",
            },
        },
        "application/ports/measurement_session.py": {
            "instrument.ports": {"MeasurementInstrumentPort"},
        },
    },
    "instrument -> infrastructure": {
        "instrument/flow/cleanup.py": {
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/measurement_adapter.py": {
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/measurement_factory.py": {
            "infrastructure.config.json_io": {"load_config_file"},
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/power_control.py": {
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/power_protection.py": {
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/power_recovery.py": {
            "infrastructure.discovery.instrument_discovery": {"InstrumentScanner"},
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/simulation_port.py": {
            "infrastructure.logging.app_logging": {"get_logger"},
        },
        "instrument/spectrum_recovery.py": {
            "infrastructure.logging.app_logging": {"get_logger"},
        },
    },
    "presentation -> app": {
        "presentation/qt/application_coordinator.py": {
            "app.gui_runtime": {
                "adopt_external_stage_result", "load_prepared_run",
                "prepare_configuration",
            },
            "app.simulation_runtime": {
                "discard_simulated_run", "prepare_simulated_run",
            },
        },
        "presentation/qt/measurement_worker_factories.py": {
            "app.gui_runtime": {"<module>"},
            "app.simulation_runtime": {"simulation_sleep_fn"},
        },
        "presentation/qt/recovery_progress.py": {
            "app.events": {"RecoveryProgressEvent"},
        },
        "presentation/qt/simulated_run.py": {
            "app.simulation_runtime": {
                "SimulatedRunAssembly", "build_simulation_port",
            },
        },
        "presentation/qt/workers.py": {
            "app.cancellation": {"CancellationToken", "MeasurementCancelled"},
            "app.gui_runtime": {"<module>"},
        },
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
    return module.split(".")[0] in forbidden_roots


def _dynamic_import_calls(tree):
    """返回 import_module/__import__ 调用，包括通过 importlib 别名调用的形式。"""
    names = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    names.add(f"{alias.asname or 'importlib'}.import_module")
                elif alias.name == "importlib.import_module":
                    names.add(alias.asname or "importlib.import_module")
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
            names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) in names
    ]


def _dynamic_import_argument(node, package):
    """解析动态导入的模块名；非字面量或非法相对导入返回 None。"""
    if not node.args:
        return None
    argument = node.args[0]
    if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
        return None
    if argument.value.startswith("."):
        try:
            return resolve_name(argument.value, package)
        except ImportError:
            return None
    return argument.value


def dependency_imports_in_tree(
    tree, source_path, forbidden_roots, *, dynamic_calls=None
):
    """返回 ``{目标模块: {导入名称}}``，行号由调用方按 AST 节点附加。

    覆盖模块级、函数内和 ``TYPE_CHECKING`` 中的绝对/相对导入，以及字面量
    ``import_module``/``__import__``。整包导入与 ``from 包 import 子模块``
    使用 ``<module>``；动态导入没有具名符号，同样使用该标记。
    """
    package = ".".join(source_path.relative_to(ROOT).with_suffix("").parts[:-1])
    found = {}

    def record(module, names=None):
        if _forbidden_module(module, forbidden_roots) and (names is None or names):
            found.setdefault(module, set()).update(
                {WHOLE_MODULE_IMPORT} if names is None else names
            )

    if dynamic_calls is None:
        dynamic_calls = _dynamic_import_calls(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                record(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                try:
                    module = resolve_name("." * node.level + (node.module or ""), package)
                except ImportError:
                    # 越过包根的相对导入不是合法的跨包依赖；其它导入门禁负责报告它。
                    continue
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
        elif isinstance(node, ast.Call) and node in dynamic_calls:
            module = _dynamic_import_argument(node, package)
            if module:
                record(module)
    return found


def dependency_import_sites(source_path, forbidden_roots):
    """返回 ``(行号, 目标模块, 导入名称)``，用于输出精确存量位置。"""
    tree = _tree(source_path)
    sites = []
    dynamic_calls = _dynamic_import_calls(tree)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom, ast.Call)):
            continue
        if isinstance(node, ast.Call) and node not in dynamic_calls:
            continue
        single_node_tree = ast.Module(body=[node], type_ignores=[])
        imports = dependency_imports_in_tree(
            single_node_tree,
            source_path,
            forbidden_roots,
            dynamic_calls=dynamic_calls,
        )
        for module, names in imports.items():
            sites.extend((node.lineno, module, name) for name in sorted(names))
    return sorted(sites)


def current_dependency_sites():
    """返回 ``方向 -> [(文件, 行号, 模块, 名称)]`` 的完整位置清单。"""
    sites = {}
    for direction, (package, forbidden_roots) in FORBIDDEN_LAYER_DEPENDENCIES.items():
        entries = []
        for path in sorted((ROOT / package).rglob("*.py")):
            entries.extend(
                (path.relative_to(ROOT).as_posix(), line, module, name)
                for line, module, name in dependency_import_sites(path, forbidden_roots)
            )
        sites[direction] = entries
    return sites


def dynamic_import_violations_in_tree(tree, source_path):
    """返回目标模块无法静态确定的动态导入 ``(行号, 表达式)``。"""
    package = ".".join(source_path.relative_to(ROOT).with_suffix("").parts[:-1])
    return [
        (node.lineno, ast.unparse(node))
        for node in _dynamic_import_calls(tree)
        if _dynamic_import_argument(node, package) is None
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


def current_dependency_baseline():
    """扫描四类禁止方向，返回 ``方向 -> 文件 -> 模块 -> 名称集合``。"""
    baseline = {}
    for direction, (package, forbidden_roots) in FORBIDDEN_LAYER_DEPENDENCIES.items():
        files = {}
        for path in sorted((ROOT / package).rglob("*.py")):
            imports = dependency_imports_in_tree(_tree(path), path, forbidden_roots)
            if imports:
                files[path.relative_to(ROOT).as_posix()] = imports
        baseline[direction] = files
    return baseline


def format_dependency_location_report(sites=None):
    """生成 Markdown 位置报告；行号仅用于审查，不参与基线身份。"""
    if sites is None:
        sites = current_dependency_sites()
    lines = [
        "# PG-04 P0 依赖违规位置清单",
        "",
        "> 由 `tests/support/architecture_imports.py` 的扫描结果生成。行号会随代码移动变化；",
        "> 门禁身份按“文件 → 模块 → 名称”比较，不使用本清单作为白名单。",
        "",
    ]
    for direction, entries in sites.items():
        lines.extend([f"## {direction}", ""])
        if not entries:
            lines.extend(["无。", ""])
            continue
        lines.extend(["| 文件 | 行号 | 模块 | 名称 |", "| --- | ---: | --- | --- |"])
        lines.extend(
            f"| `{file}` | {line} | `{module}` | `{name}` |"
            for file, line, module, name in entries
        )
        lines.append("")
    return "\n".join(lines)


def baseline_differences(actual, declared):
    """返回新增与过期条目；行号变化不影响基线身份。"""
    added = []
    removed = []
    for direction in sorted(set(actual) | set(declared)):
        actual_files = actual.get(direction, {})
        declared_files = declared.get(direction, {})
        for file in sorted(set(actual_files) | set(declared_files)):
            actual_modules = actual_files.get(file, {})
            declared_modules = declared_files.get(file, {})
            for module in sorted(set(actual_modules) | set(declared_modules)):
                actual_names = actual_modules.get(module, set())
                declared_names = declared_modules.get(module, set())
                new_names = sorted(actual_names - declared_names)
                stale_names = sorted(declared_names - actual_names)
                if new_names:
                    added.append(f"{direction}: {file} imports {module}: {new_names}")
                if stale_names:
                    removed.append(
                        f"{direction}: {file} no longer imports {module}: {stale_names}"
                    )
    return added, removed
