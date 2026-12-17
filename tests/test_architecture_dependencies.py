import ast
from importlib.util import resolve_name
import tempfile
import unittest
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

from tests.support import architecture_imports
from tools.compile_check import python_sources
from tests.support.architecture_imports import (
    FORBIDDEN_LAYER_DEPENDENCIES,
    PRESENTATION_STARTUP_APP_IMPORTS,
    UNRESOLVED_DYNAMIC_IMPORT,
    current_dependency_violations,
    current_dynamic_import_violations,
    dependency_import_sites,
    dynamic_import_violations_in_tree,
    dependency_imports_in_tree,
    presentation_startup_app_import_violations,
)


ROOT = Path(__file__).parents[1]

PAGE_SOURCES = tuple(
    ROOT / "presentation" / "qt" / name
    for name in ("cable_loss_page.py", "driver_mapping_page.py", "amplifier_page.py")
)
CONTROLLER_SOURCE = ROOT / "presentation" / "qt" / "measurement_controller.py"
MAIN_WINDOW_SOURCE = ROOT / "presentation" / "qt" / "main_window.py"
COORDINATOR_SOURCE = ROOT / "presentation" / "qt" / "application_coordinator.py"
MEASUREMENT_STATE_FIELDS = {
    "current_worker",
    "instrument_ctrl",
    "instrument_worker",
    "real_time_data",
    "rt_frequency_list",
    "rt_current_freq_index",
    "rt_user_browsing",
}
LEGACY_MAIN_WINDOW_MEASUREMENT_WRITES = {
    "instrument_ctrl",
    "instrument_worker",
    "real_time_data",
    "rt_frequency_list",
    "rt_current_freq_index",
    "rt_user_browsing",
}
FORBIDDEN_PAGE_IMPORT_ROOTS = {
    "enhanced_workers",
    "result_storage",
    "pyvisa",
    "visa",
    "scpi",
    "hardware",
    "instrument",
    "instrument_control",
}
# 任务 6 已删除的历史兼容根入口；生产包与测试都不得再导入或重新引入。
DELETED_ROOT_MODULES = {
    "enhanced_main_gui",
    "legacy_config_conversion",
    "llm",
    "web_search_tools",
    "instrument_control",
    "data_visualization",
    "connection_diagrams",
    "persistence",
    # 技术债步骤 4 已整文件退役的旧测量入口（含主功放旧实现）。
    "cable_loss_measurement",
    "driver_power_mapping",
    "amplifier_measurement",
    "app.legacy_amplifier_measurement",
    # 技术债步骤 6 已退役的旧结果解析转发入口。
    "result_reading",
    # 技术债步骤 16 已退役的纯再导出兼容模块（日志、路径、计算、服务、生命周期）。
    "app_logging",
    "project_paths",
    "measurement_calculations",
    "measurement_services",
    "measurement_lifecycle",
}
FORBIDDEN_CONTROLLER_IMPORT_ROOTS = FORBIDDEN_PAGE_IMPORT_ROOTS | {
    "cable_loss_measurement",
    "driver_power_mapping",
    "amplifier_measurement",
    "app",
    "infrastructure",
    "workers",
}
FORBIDDEN_MEASUREMENT_CALLS = {
    "create_cable_loss_measurement",
    "create_driver_mapping_measurement",
    "create_amplifier_measurement",
}
MEASUREMENT_WORKERS = {
    "CableLossWorker",
    "DriverMappingWorker",
    "AmplifierWorker",
}

@lru_cache(maxsize=None)
def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8-sig"), str(path))


def _imported_modules(tree):
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, alias.asname, alias.name.split(".")[0]) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imports.extend(
                (module, alias.asname or alias.name, alias.name)
                for alias in node.names
            )
    return tuple(imports)


def _module_has_forbidden_root(module, forbidden_roots):
    parts = module.lower().split(".")
    return any(part in {root.lower() for root in forbidden_roots} for part in parts)


def _called_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dotted_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _method_source(path, name):
    return next(
        node for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


def _call_positions(method, names):
    positions = []
    for name in names:
        positions.append(next(
            node.lineno for node in ast.walk(method)
            if isinstance(node, ast.Call) and _dotted_name(node.func) == name
        ))
    return positions


def _private_double_imports(path, tree):
    """按当前包解析导入，覆盖绝对、相对及嵌套子包的测试模块导入。"""
    package = ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])
    violations = []
    for node in ast.walk(tree):
        candidates = []
        if isinstance(node, ast.Import):
            candidates.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            candidates.append(module)
            candidates.extend(f"{module}.{alias.name}" for alias in node.names)
        for candidate in candidates:
            parts = candidate.split(".")
            if "integration" not in parts:
                continue
            integration_index = parts.index("integration")
            if any(part.startswith("test_") for part in parts[integration_index + 1:]):
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: {candidate}")
    return violations


def _worker_aliases(tree):
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[-1] == "workers":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name in MEASUREMENT_WORKERS
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith(".workers"):
                    aliases.add(alias.asname or alias.name.split(".")[-1])
    return aliases


def _worker_construction_violations(tree):
    aliases = _worker_aliases(tree)
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = _called_name(node.func)
        if called in MEASUREMENT_WORKERS or called in aliases:
            violations.append(node)
        elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            if node.func.value.id in aliases and node.func.attr in MEASUREMENT_WORKERS:
                violations.append(node)
    return violations


def _main_window_class(tree):
    return _class_node(tree, "MainWindow")


def _class_node(tree, name):
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"{name} 未找到")


def _self_attr_writes(class_node):
    """返回类中 ``self.<attr> = ...`` 形式写入的属性名集合。"""
    writes = set()
    for node in ast.walk(class_node):
        targets = []
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        for target in targets:
            for child in ast.walk(target):
                if (
                    isinstance(child, ast.Attribute)
                    and isinstance(child.value, ast.Name)
                    and child.value.id == "self"
                ):
                    writes.add(child.attr)
    return writes


def _main_window_measurement_writes(tree):
    writes = set()
    for node in ast.walk(_main_window_class(tree)):
        targets = []
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        for target in targets:
            for child in ast.walk(target):
                if (
                    isinstance(child, ast.Attribute)
                    and isinstance(child.value, ast.Name)
                    and child.value.id == "self"
                    and child.attr in MEASUREMENT_STATE_FIELDS
                ):
                    writes.add(child.attr)
    return writes


def _production_sources():
    """Return every project Python source outside tests and tooling helpers."""
    excluded_parts = {".git", "__pycache__", "tests"}
    return sorted(
        path
        for path in python_sources(ROOT)
        if not (set(path.relative_to(ROOT).parts) & excluded_parts)
    )


def _legacy_imports(tree):
    """Find statically identifiable imports of the legacy worker module."""
    violations = []
    dynamic_import_names = {"import_module"}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            dynamic_import_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(
                alias.name == "enhanced_workers"
                or alias.name.startswith("enhanced_workers.")
                for alias in node.names
            ):
                violations.append(node)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "enhanced_workers" or any(
                alias.name == "enhanced_workers" for alias in node.names
            ):
                violations.append(node)
        elif isinstance(node, ast.Call):
            is_dynamic_import = (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "importlib"
                and node.func.attr == "import_module"
            ) or (
                isinstance(node.func, ast.Name)
                and node.func.id in dynamic_import_names | {"__import__"}
            )
            if is_dynamic_import and node.args:
                module_name = node.args[0]
                if isinstance(module_name, ast.Constant) and isinstance(module_name.value, str):
                    if module_name.value == "enhanced_workers" or module_name.value.startswith(
                        "enhanced_workers."
                    ):
                        violations.append(node)
    return violations


def _package_root_import_violations(packages, forbidden_roots):
    """Return production-package imports of forbidden legacy root modules."""
    violations = []
    for package in packages:
        for source_path in (ROOT / package).rglob("*.py"):
            for node in ast.walk(_tree(source_path)):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules = [node.module or ""]
                else:
                    # 相对导入始终停留在同一个正式包内，不是根入口转发。
                    continue
                for module in modules:
                    if module.split(".")[0] in forbidden_roots:
                        violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
    return violations


class LayerDependencyMatrixTests(unittest.TestCase):
    """PG-04 G2：完整包级矩阵，任何跨层依赖都直接失败，不保留临时基线。"""

    def test_package_matrix_has_no_violation_in_any_forbidden_direction(self):
        actual = current_dependency_violations()
        self.assertEqual(
            set(actual),
            set(FORBIDDEN_LAYER_DEPENDENCIES),
            "包级矩阵必须覆盖全部禁止方向",
        )
        for direction, violations in actual.items():
            with self.subTest(direction=direction):
                self.assertEqual(
                    violations,
                    {},
                    "禁止方向出现跨层依赖；请经 application 端口注入，而不是扩充基线: "
                    + "; ".join(
                        f"{file} imports {module}: {sorted(names)}"
                        for file, modules in violations.items()
                        for module, names in modules.items()
                    ),
                )

    def test_forbidden_direction_counterexample_is_detected(self):
        """写入一条 application -> app 导入时，包级判定必须失败。"""
        path = ROOT / "application" / "counterexample.py"
        tree = ast.parse("from app.events import MessageEvent\n")
        detected = dependency_imports_in_tree(
            tree, path, FORBIDDEN_LAYER_DEPENDENCIES["application -> app"][1]
        )
        self.assertEqual(detected, {"app.events": {"MessageEvent"}})

    def test_relative_forms_stay_inside_the_package_and_cannot_bypass_the_allowlist(self):
        """相对导入按所在包解析；动态相对导入不能借 ``package`` 参数跨包。

        静态相对导入只落到同一个顶层包；``import_module`` 的相对名字由显式
        ``package`` 决定，因此把它写成动态导入也不能绕过启动白名单。
        """
        path = ROOT / "presentation" / "qt" / "quick" / "configuration_window.py"
        tree = ast.parse(
            "from ..pages import PageContext\n"
            "from .measurements import local\n"
        )
        self.assertEqual(
            dependency_imports_in_tree(tree, path, frozenset({"app"})), {}
        )
        # 同一份导入若写成绝对路径就会命中，说明不是目录或文件豁免。
        absolute = ast.parse("from app.qt_composition import default_paths\n")
        self.assertEqual(
            dependency_imports_in_tree(absolute, path, frozenset({"app"})),
            {"app.qt_composition": {"default_paths"}},
        )
        self.assertEqual(
            presentation_startup_app_import_violations(absolute, path), []
        )
        dynamic = ast.parse(
            "from importlib import import_module\n"
            "import_module('.qt_composition', package='app')\n"
        )
        self.assertEqual(
            presentation_startup_app_import_violations(dynamic, path),
            [("app.qt_composition", "<module>")],
            "动态相对导入不能借 package 参数绕过白名单",
        )

    def test_package_matrix_reports_each_offending_file(self):
        """矩阵不只返回四个方向：每个方向的违规文件都必须被点名。"""
        cases = {
            "application -> app": (
                "application/dto/app_offender.py",
                "from app.gui_runtime import connect_instruments\n",
                {"app.gui_runtime": {"connect_instruments"}},
            ),
            "application -> instrument": (
                "application/dto/instrument_offender.py",
                "from instrument.ports import InstrumentSession\n",
                {"instrument.ports": {"InstrumentSession"}},
            ),
            "instrument -> infrastructure": (
                "instrument/infrastructure_offender.py",
                "from infrastructure.logging.app_logging import get_logger\n",
                {"infrastructure.logging.app_logging": {"get_logger"}},
            ),
            "presentation -> app": (
                "presentation/qt/app_offender.py",
                "from app.gui_runtime import connect_instruments\n",
                {"app.gui_runtime": {"connect_instruments"}},
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative, source, _expected in cases.values():
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source, encoding="utf-8")
            with patch.object(architecture_imports, "ROOT", root):
                violations = architecture_imports.current_dependency_violations()
        for direction, (relative, _source, expected) in cases.items():
            with self.subTest(direction=direction):
                self.assertEqual(violations[direction], {relative: expected})

    def test_from_import_submodule_resolution_checks_module_existence_live(self):
        """``from 包 import 子模块`` 的模块存在性必须实时检查，不能复用旧判定。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "app"
            package.mkdir()
            (package / "__init__.py").write_text("", encoding="utf-8")
            submodule = package / "sub.py"
            submodule.write_text("", encoding="utf-8")
            source_path = root / "application" / "consumer.py"
            tree = ast.parse("from app import sub\n")
            with patch.object(architecture_imports, "ROOT", root):
                self.assertEqual(
                    dependency_imports_in_tree(tree, source_path, frozenset({"app"})),
                    {"app.sub": {"<module>"}},
                )
                submodule.unlink()
                self.assertEqual(
                    dependency_imports_in_tree(tree, source_path, frozenset({"app"})),
                    {"app": {"sub"}},
                )

    def test_presentation_startup_imports_are_limited_to_declared_symbols(self):
        """启动白名单与生产导入同步，presentation 违规矩阵保持为空。"""
        actual = {}
        for path in sorted((ROOT / "presentation").rglob("*.py")):
            tree = _tree(path)
            self.assertEqual(
                presentation_startup_app_import_violations(tree, path),
                [],
                str(path.relative_to(ROOT)),
            )
            relative = path.relative_to(ROOT).as_posix()
            if relative in PRESENTATION_STARTUP_APP_IMPORTS:
                actual[relative] = dependency_imports_in_tree(
                    tree, path, frozenset({"app"})
                )
        self.assertEqual(actual, PRESENTATION_STARTUP_APP_IMPORTS)
        self.assertEqual(current_dependency_violations()["presentation -> app"], {})

    def test_presentation_startup_allowlist_rejects_same_name_in_other_file(self):
        path = ROOT / "presentation" / "qt" / "nested" / "main_window.py"
        tree = ast.parse("from app.qt_composition import default_paths\n")
        self.assertEqual(
            presentation_startup_app_import_violations(tree, path),
            [("app.qt_composition", "default_paths")],
        )

    def test_presentation_startup_allowlist_rejects_expanded_import_forms(self):
        path = ROOT / "presentation" / "qt" / "main_window.py"
        cases = {
            "extra symbol": (
                "from app.qt_composition import default_paths, "
                "create_prepared_run\n"
            ),
            "wildcard": "from app.qt_composition import *\n",
            "module import": "import app.qt_composition\n",
            "other app module": "from app.gui_runtime import default_paths\n",
            "dynamic importlib": (
                "import importlib\nimportlib.import_module('app.qt_composition')\n"
            ),
            "dynamic alias": (
                "from importlib import import_module as load\n"
                "load('app.qt_composition')\n"
            ),
            "dynamic builtin": "__import__('app.qt_composition')\n",
            "dynamic relative package": (
                "from importlib import import_module\n"
                "import_module('.qt_composition', package='app')\n"
            ),
            "dynamic builtins alias": (
                "import builtins as builtins_alias\n"
                "builtins_alias.__import__('app.qt_composition')\n"
            ),
            "dynamic builtin relative level": (
                "__import__('qt_composition', {'__package__': 'app'}, level=1)\n"
            ),
            "dynamic unresolvable package": (
                "from importlib import import_module\n"
                "import_module('.qt_composition', package=destination)\n"
            ),
        }
        expected = {
            "extra symbol": [
                ("app.qt_composition", "create_prepared_run"),
            ],
            "wildcard": [("app.qt_composition", "*")],
            "module import": [("app.qt_composition", "<module>")],
            "other app module": [("app.gui_runtime", "default_paths")],
            "dynamic importlib": [("app.qt_composition", "<module>")],
            "dynamic alias": [("app.qt_composition", "<module>")],
            "dynamic builtin": [("app.qt_composition", "<module>")],
            "dynamic relative package": [("app.qt_composition", "<module>")],
            "dynamic builtins alias": [("app.qt_composition", "<module>")],
            "dynamic builtin relative level": [("app.qt_composition", "<module>")],
            "dynamic unresolvable package": [
                (
                    UNRESOLVED_DYNAMIC_IMPORT,
                    "2: import_module('.qt_composition', package=destination)",
                )
            ],
        }
        for label, source in cases.items():
            with self.subTest(case=label):
                self.assertEqual(
                    presentation_startup_app_import_violations(ast.parse(source), path),
                    expected[label],
                )

    def test_presentation_startup_allowlist_accepts_exact_type_checking_and_nested(self):
        path = ROOT / "presentation" / "qt" / "main_window.py"
        tree = ast.parse(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from app.qt_composition import default_paths\n"
            "def configure():\n"
            "    from app.qt_composition import build_coordinator_kwargs\n"
        )
        self.assertEqual(presentation_startup_app_import_violations(tree, path), [])

    def test_startup_allowlist_does_not_weaken_relative_import_scanning(self):
        path = ROOT / "presentation" / "qt" / "quick" / "configuration_window.py"
        tree = ast.parse(
            "from . import local\n"
            "from ....app import invalid_beyond_top_level\n"
        )
        self.assertEqual(
            dependency_imports_in_tree(tree, path, frozenset({"app"})),
            {},
        )
        self.assertEqual(presentation_startup_app_import_violations(tree, path), [])

    def test_c4_business_presentation_modules_have_no_app_factories(self):
        """C4：协调器与 worker 只消费注入工厂，不反向导入 app。"""
        for relative in (
            "presentation/qt/application_coordinator.py",
            "presentation/qt/measurement_session.py",
            "presentation/qt/measurement_worker_factories.py",
            "presentation/qt/workers.py",
        ):
            tree = _tree(ROOT / relative)
            self.assertEqual(
                dependency_imports_in_tree(
                    tree, ROOT / relative, frozenset({"app"})
                ),
                {},
                relative,
            )
            self.assertEqual(dynamic_import_violations_in_tree(tree, ROOT / relative), [])
        workers_source = (ROOT / "presentation/qt/workers.py").read_text(
            encoding="utf-8-sig"
        )
        self.assertNotIn("_default_factory", workers_source)

    def test_prepared_run_contract_does_not_depend_on_app(self):
        """C1：application/presentation 只能从 application 导入运行数据契约。"""
        offenders = []
        for package in ("application", "presentation"):
            for path in (ROOT / package).rglob("*.py"):
                for module, _alias, _name in _imported_modules(_tree(path)):
                    if module == "app.run_context" or module.startswith("app.run_context."):
                        offenders.append(str(path.relative_to(ROOT)))
        self.assertEqual(offenders, [])

    def test_simulation_contracts_stay_in_application(self):
        """C2：仿真 DTO/端口与快放时序不依赖 app 或基础设施实现。"""
        contract_paths = (
            ROOT / "application" / "dto" / "simulated_run.py",
            ROOT / "application" / "ports" / "simulation.py",
            ROOT / "application" / "measurements" / "timing.py",
            ROOT / "presentation" / "qt" / "simulated_run.py",
        )
        offenders = []
        for path in contract_paths:
            for module, _alias, _name in _imported_modules(_tree(path)):
                if module.split(".")[0] in {"app", "infrastructure"}:
                    offenders.append(f"{path.relative_to(ROOT)} imports {module}")
        self.assertEqual(offenders, [])
        worker_factory = ROOT / "presentation" / "qt" / "measurement_worker_factories.py"
        self.assertNotIn(
            "app.simulation_runtime",
            {module for module, _alias, _name in _imported_modules(_tree(worker_factory))},
            "worker 快放时序必须消费 application 实现，不能导入 app 仿真装配",
        )

    def test_external_stage_adoption_stays_in_application(self):
        """C3：采用逻辑与窄端口归 application，协调器不得函数内导入 app。"""
        contract_paths = (
            ROOT / "application" / "run_stage_adoption.py",
            ROOT / "application" / "ports" / "stage_result_adoption.py",
        )
        for path in contract_paths:
            for module, _alias, _name in _imported_modules(_tree(path)):
                self.assertNotIn(
                    module.split(".")[0],
                    {"app", "infrastructure"},
                    f"{path.relative_to(ROOT)} imports {module}",
                )
        for relative in (
            "presentation/qt/application_coordinator.py",
            "presentation/qt/measurement_session.py",
        ):
            app_imports = {
                (module, name)
                for module, _alias, name in _imported_modules(_tree(ROOT / relative))
                if module.split(".")[0] == "app"
            }
            self.assertNotIn(("app.gui_runtime", "adopt_external_stage_result"), app_imports)

    def test_scanner_covers_all_static_import_forms_and_type_checking(self):
        path = ROOT / "application" / "nested" / "deeper" / "baseline_example.py"
        source = (
            "import app.cancellation as cancellation\n"
            "from app import run_context\n"
            "from app.gui_runtime import load_prepared_run as load\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from instrument.ports import MeasurementInstrumentPort\n"
            "def nested():\n"
            "    from . import local\n"
            "    from ....app import invalid_beyond_top_level\n"
        )
        self.assertEqual(
            dependency_imports_in_tree(ast.parse(source), path, frozenset({"app", "instrument"})),
            {
                "app.cancellation": {"<module>"},
                "app.run_context": {"<module>"},
                "app.gui_runtime": {"load_prepared_run"},
                "instrument.ports": {"MeasurementInstrumentPort"},
            },
        )

    def test_scanner_covers_literal_dynamic_imports_and_aliases(self):
        path = ROOT / "application" / "baseline_example.py"
        source = (
            "import importlib as loader\n"
            "from importlib import import_module as load\n"
            "loader.import_module('app.events')\n"
            "load('instrument.ports')\n"
            "__import__('app.cancellation')\n"
            "loader.import_module(module_name)\n"
        )
        self.assertEqual(
            dependency_imports_in_tree(
                ast.parse(source), path, frozenset({"app", "instrument"})
            ),
            {
                "app.events": {"<module>"},
                "instrument.ports": {"<module>"},
                "app.cancellation": {"<module>"},
            },
        )

    def test_dynamic_import_sites_keep_aliases_and_line_numbers(self):
        path = ROOT / "application" / "baseline_example.py"
        tree = ast.parse(
            "import importlib as loader\n"
            "loader.import_module('app.events')\n"
            "__import__('app.cancellation')\n"
        )
        with patch("tests.support.architecture_imports._tree", return_value=tree):
            self.assertEqual(
                dependency_import_sites(path, frozenset({"app"})),
                [
                    (2, "app.events", "<module>"),
                    (3, "app.cancellation", "<module>"),
                ],
            )

    def test_nonliteral_dynamic_imports_are_rejected(self):
        self.assertEqual(current_dynamic_import_violations(), [])
        path = ROOT / "application" / "baseline_example.py"
        source = (
            "import importlib\n"
            "importlib.import_module('app.' + module_name)\n"
        )
        tree = ast.parse(source)
        self.assertEqual(
            dependency_imports_in_tree(tree, path, frozenset({"app"})), {}
        )
        self.assertEqual(
            dynamic_import_violations_in_tree(tree, path),
            [(2, "importlib.import_module('app.' + module_name)")],
        )

    def test_scanner_reports_precise_sites_without_a_writable_baseline(self):
        path = ROOT / "application" / "dto" / "measurement_requests.py"
        sites = dependency_import_sites(
            path, FORBIDDEN_LAYER_DEPENDENCIES["application -> app"][1]
        )
        self.assertTrue(all(line > 0 for line, _module, _name in sites))
        self.assertEqual(sites, [])

    def test_matrix_fails_on_a_new_direction_violation(self):
        """新增违规不能靠“与空矩阵等价”通过；矩阵扫描本身必须报告它。"""
        direction = "application -> app"
        path = ROOT / "application" / "dto" / "measurement_requests.py"
        self.assertEqual(current_dependency_violations()[direction], {})
        detected = dependency_imports_in_tree(
            ast.parse("from app.events import MessageEvent\n"),
            path,
            FORBIDDEN_LAYER_DEPENDENCIES[direction][1],
        )
        self.assertEqual(
            detected,
            {"app.events": {"MessageEvent"}},
            "矩阵必须拒绝新增 application -> app 依赖",
        )


class ProductionDependencyTests(unittest.TestCase):
    def test_production_code_uses_path_service_instead_of_global_path_constants(self):
        forbidden_names = {
            "PROJECT_ROOT", "TEST_RESULTS_DIR", "CONFIG_FILE", "CABLE_LOSS_FILE",
            "LOGS_DIR", "ASSETS_DIR", "ICONS_DIR", "IMAGES_DIR", "TEMP_DIR",
        }
        allowed = {
            ROOT / "infrastructure" / "filesystem" / "paths.py",
            ROOT / "infrastructure" / "config" / "json_io.py",
            ROOT / "infrastructure" / "persistence" / "json_result_repository.py",
            ROOT / "infrastructure" / "logging" / "app_logging.py",
            ROOT / "tests" / "test_project_paths.py",
            ROOT / "tests" / "test_config_io.py",
            ROOT / "tests" / "test_json_result_repository.py",
        }
        violations = []
        for source_path in _production_sources():
            if source_path in allowed:
                continue
            tree = _tree(source_path)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "infrastructure.filesystem.paths":
                    names = {alias.name for alias in node.names}
                    violations.extend(
                        f"{source_path.relative_to(ROOT)} imports {name}"
                        for name in names & forbidden_names
                    )
        self.assertEqual(violations, [])

    def test_domain_configuration_does_not_depend_on_infrastructure(self):
        forbidden = {"infrastructure", "json", "pathlib", "pyvisa", "PySide6", "PyQt5"}
        violations = []
        for source_path in (ROOT / "domain" / "configuration").rglob("*.py"):
            tree = _tree(source_path)
            for module, _alias, _name in _imported_modules(tree):
                root = module.split(".")[0]
                if root in forbidden:
                    violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
        self.assertEqual(violations, [], "配置领域层不得依赖基础设施或文件格式: " + "; ".join(violations))

    def test_application_configuration_service_depends_on_port_not_json_repository(self):
        source_path = ROOT / "application" / "configuration_service.py"
        imports = _imported_modules(_tree(source_path))
        modules = {module for module, _alias, _name in imports}
        self.assertIn("application.ports.config_repository", modules)
        self.assertNotIn("infrastructure.config.json_config_repository", modules)

    def test_production_code_does_not_use_legacy_configuration_modules(self):
        forbidden = {
            "config_models",
            "config_io",
            "config_validation",
            "infrastructure.persistence.json_config_repository",
        }
        violations = []
        for source_path in _production_sources():
            for module, _alias, _name in _imported_modules(_tree(source_path)):
                if module in forbidden:
                    violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
        self.assertEqual(violations, [])

    def test_configuration_legacy_persistence_path_is_removed(self):
        self.assertFalse(
            (ROOT / "infrastructure" / "persistence" / "json_config_repository.py").exists()
        )

    def test_persistence_implementations_have_one_infrastructure_boundary(self):
        result_adapter_path = ROOT / "infrastructure" / "persistence" / "result_repository.py"
        result_adapter = _tree(result_adapter_path)
        storage_source = (
            ROOT / "infrastructure" / "persistence" / "json_result_repository.py"
        ).read_text(encoding="utf-8-sig")
        history_path = ROOT / "infrastructure" / "persistence" / "result_history_repository.py"

        self.assertFalse(
            (ROOT / "result_storage.py").exists(),
            "步骤 3 已删除 result_storage 兼容转发模块，不得重新引入",
        )
        self.assertNotIn(
            "result_storage",
            {
                module.split(".")[0]
                for module, _alias, _name in _imported_modules(result_adapter)
            },
        )
        # 正式结果存储不得承载旧历史目录扫描；它只负责运行目录结果。
        for forbidden in (
            "history_result_files",
            "latest_history_result_file",
            "HISTORY_RESULT_TYPES",
            "FIXED_RESULT_FILENAMES",
            "TIMESTAMPED_RESULT_PREFIXES",
        ):
            self.assertNotIn(forbidden, storage_source)
        # 旧全局历史适配器已整文件退役，历史查看只读正式运行目录结果。
        self.assertFalse(
            history_path.exists(),
            "步骤 6 已删除旧的全局历史仓储，历史查看不得再扫描 test_results 根目录",
        )
        self.assertTrue((ROOT / "infrastructure" / "persistence" / "json_result_repository.py").is_file())

    def test_configuration_surface_owns_configuration_ui(self):
        source = MAIN_WINDOW_SOURCE.read_text(encoding="utf-8-sig")
        tree = _tree(MAIN_WINDOW_SOURCE)
        methods = {
            node.name
            for node in _main_window_class(tree).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertNotIn("create_power_supply_config", methods)
        self.assertNotIn("create_power_assignment_config", methods)

    def test_configuration_modules_do_not_depend_on_main_window(self):
        for path in (Path("presentation/qt/test_configuration_host.py"), Path("presentation/qt/config_form_state.py")):
            source = path.read_text(encoding="utf-8-sig")
            self.assertNotIn("enhanced_main_gui", source)
            self.assertNotIn("MeasurementController", source)

    def test_main_window_registers_pages_without_legacy_builder(self):
        source = MAIN_WINDOW_SOURCE.read_text(encoding="utf-8-sig")
        self.assertNotIn("_legacy_tab", source)
        self.assertNotIn("on_measurement_finished", source)
        self.assertIn("self.create_test_config_tab()", source)
        self.assertNotIn("build_visualization", source)
        self.assertNotIn("create_visualization_tab", source)
        self.assertIn("self.tab_widget.addTab(page, definition.title)", source)
        # 步骤 18：历史运行页已从标签栏移除，窗口不再构造它或为它准备上下文。
        self.assertNotIn("build_run_history", source)
        self.assertNotIn("create_run_history_tab", source)
        self.assertNotIn("run_history_page", source)

    def test_main_window_has_no_history_page_refresh_wiring(self):
        """步骤 18：测量完成信号不再刷新已移除的历史运行页。"""
        source = MAIN_WINDOW_SOURCE.read_text(encoding="utf-8-sig")
        self.assertNotIn("refresh_history", source)
        self.assertIn(
            "self.measurement_controller.signals.thread_finished.connect(",
            source,
            "线程结束的端口释放连接不能被历史页移除连带删掉",
        )

    def test_main_window_separates_instrument_worker_callbacks(self):
        source = MAIN_WINDOW_SOURCE.read_text(encoding="utf-8-sig")
        binding_source = MAIN_WINDOW_SOURCE.with_name("connection_worker_binding.py").read_text(encoding="utf-8")
        self.assertIn("self._connection_binding.bind(worker)", source)
        self.assertIn("WorkerLifecycleCoordinator(", binding_source)
        self.assertNotIn("self.sender()", binding_source)
        self.assertNotIn("_is_current_connection_signal", binding_source)
        # 五类业务信号全部经过绑定身份过滤，message 不再绕过 lifecycle。
        binding_handlers = next(
            node.args[0] for node in ast.walk(_tree(MAIN_WINDOW_SOURCE.with_name("connection_worker_binding.py")))
            if isinstance(node, ast.Call) and _dotted_name(node.func) == "WorkerLifecycleCoordinator"
            and node.args and isinstance(node.args[0], ast.Dict)
        )
        handlers = {
            key.value: _dotted_name(value) for key, value in zip(binding_handlers.keys, binding_handlers.values)
        }
        for name in ("result", "finished", "stopped", "error", "message"):
            self.assertTrue(handlers.get(name, "").startswith("self._on_connection_"))
        self.assertNotIn("worker.signals.", binding_source)
        coordinator_path = MAIN_WINDOW_SOURCE.with_name("application_coordinator.py")
        manager_path = coordinator_path.with_name("instrument_worker_manager.py")
        finalization_tree = _tree(coordinator_path.with_name("run_finalization.py"))
        manager_tree = _tree(manager_path)
        lifecycle_calls = [
            node for node in ast.walk(manager_tree)
            if isinstance(node, ast.Call) and _dotted_name(node.func) == "WorkerLifecycleCoordinator"
        ]
        self.assertTrue(any(
            len(node.args) > 1 and _dotted_name(node.args[1]) == "self._on_connection_thread_finished"
            for node in lifecycle_calls
        ))
        self.assertIn("self._connection_thread_lifecycle.bind", {
            _dotted_name(node.func) for node in ast.walk(manager_tree) if isinstance(node, ast.Call)
        })
        self.assertIn("self._workers.start_connection", {
            _dotted_name(node.func) for node in ast.walk(finalization_tree) if isinstance(node, ast.Call)
        })
        cleanup = _method_source(manager_path, "cleanup_connection")
        # 只约束真实调用顺序，不锁定参数排版、局部变量名或无关文本位置。
        ordered = _call_positions(cleanup, (
            "self.adopt_worker_port", "take_port", "self._close_handoff_port",
            "cleanup", "lifecycle.disconnect", "worker.deleteLater",
        ))
        self.assertEqual(ordered, sorted(ordered), "端口必须先于 Qt binding 和对象收尾")
        cleanup_call_line = next(
            node.lineno for node in ast.walk(cleanup)
            if isinstance(node, ast.Call) and _dotted_name(node.func) == "cleanup"
        )
        cleanup_assignment_line = next(
            node.lineno for node in ast.walk(cleanup)
            if isinstance(node, ast.Assign) and any(
                _dotted_name(target) == "self._connection_cleanup" for target in node.targets
            )
        )
        self.assertLess(
            cleanup_call_line, cleanup_assignment_line,
            "业务 cleanup 失败时必须保留 worker 与 cleanup 供重试",
        )
        self.assertTrue(any(
            isinstance(node, ast.Try) and any(
                _dotted_name(call.func) == "lifecycle.disconnect"
                for statement in node.finalbody for call in ast.walk(statement)
                if isinstance(call, ast.Call)
            )
            for node in ast.walk(cleanup)
        ), "解绑必须位于 finally，cleanup 失败也不能留下活动 binding")
        stop = _method_source(manager_path, "stop")
        self.assertNotIn("processEvents", {
            _dotted_name(node.func) for node in ast.walk(stop) if isinstance(node, ast.Call)
        }, "主动停止不得先提交已排队的连接结果")
        self.assertIn("self.cleanup_connection", {
            _dotted_name(node.func) for node in ast.walk(stop) if isinstance(node, ast.Call)
        })
        recovery = _method_source(manager_path, "start_recovery")
        recovery_calls = {
            _dotted_name(node.func) for node in ast.walk(recovery) if isinstance(node, ast.Call)
        }
        self.assertIn("WorkerLifecycleCoordinator", recovery_calls)
        self.assertIn("self._on_recovery_business_finished", {
            _dotted_name(node) for node in ast.walk(recovery) if isinstance(node, ast.Attribute)
        })
        self.assertIn("self._on_recovery_thread_finished", {
            _dotted_name(node) for node in ast.walk(recovery) if isinstance(node, ast.Attribute)
        })
        self.assertFalse(any(
            isinstance(node, ast.Assign)
            and any(_dotted_name(target) == "self._connection_shutdown_requested" for target in node.targets)
            and isinstance(node.value, ast.Constant) and node.value.value is False
            for node in ast.walk(stop)
        ), "停止超时后不得在 stop 内恢复连接结果投递")
        self.assertIn(
            "error_callback=lambda message: self.on_measurement_error(message)",
            source,
        )
        for callback in ("on_instrument_error", "on_instrument_stopped"):
            method = next(
                node
                for node in _main_window_class(_tree(MAIN_WINDOW_SOURCE)).body
                if isinstance(node, ast.FunctionDef) and node.name == callback
            )
            callback_source = ast.get_source_segment(source, method)
            self.assertNotIn("stage1_measurement_btn", callback_source)
            self.assertNotIn("driver_mapping_btn", callback_source)
            self.assertNotIn("amplifier_test_btn", callback_source)

    def test_production_modules_do_not_import_enhanced_workers(self):
        violations = []
        for source_path in _production_sources():
            tree = ast.parse(source_path.read_text(encoding="utf-8-sig"), str(source_path))
            if _legacy_imports(tree):
                violations.append(str(source_path.relative_to(ROOT)))

        self.assertEqual(violations, [], "生产模块不得依赖 enhanced_workers: " + ", ".join(violations))

    def test_application_assembly_has_no_hardware_or_qt_imports(self):
        forbidden = {"pyvisa", "PySide6", "PyQt5"}
        violations = []
        for package in ("app", "application"):
            for source_path in (ROOT / package).rglob("*.py"):
                tree = ast.parse(source_path.read_text(encoding="utf-8-sig"), str(source_path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or ""]
                    else:
                        continue
                    if any(name == value or name.startswith(value + ".") for name in names for value in forbidden):
                        violations.append(str(source_path.relative_to(ROOT)))

        self.assertEqual(violations, [], "应用层不得直接依赖硬件或 Qt: " + ", ".join(violations))

    def test_application_inputs_do_not_import_infrastructure(self):
        violations = []
        for source_path in (ROOT / "application").rglob("*.py"):
            tree = _tree(source_path)
            for module, _alias, _name in _imported_modules(tree):
                if module == "infrastructure" or module.startswith("infrastructure."):
                    violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
        self.assertEqual(violations, [], "应用层不得反向依赖基础设施: " + "; ".join(violations))

    def test_analysis_layer_does_not_import_infrastructure(self):
        violations = []
        for source_path in (ROOT / "analysis").rglob("*.py"):
            tree = _tree(source_path)
            for module, _alias, _name in _imported_modules(tree):
                if module == "infrastructure" or module.startswith("infrastructure."):
                    violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
        self.assertEqual(violations, [], "分析层不得依赖基础设施: " + "; ".join(violations))

    def test_deleted_root_modules_are_absent_and_unimported(self):
        for module in DELETED_ROOT_MODULES:
            module_path = ROOT / (module.replace(".", "/") + ".py")
            self.assertFalse(
                module_path.exists(), f"{module} 已删除，不应再存在源文件"
            )
            self.assertFalse(
                (ROOT / module / "__init__.py").exists(),
                f"{module} 包已删除，不应再存在",
            )

        packages = ("app", "application", "presentation", "infrastructure", "instrument")
        violations = _package_root_import_violations(packages, DELETED_ROOT_MODULES)
        self.assertEqual(
            violations,
            [],
            "生产包不得导入已删除的历史入口: " + "; ".join(violations),
        )

        test_violations = []
        for source_path in (ROOT / "tests").rglob("*.py"):
            for module, _alias, _name in _imported_modules(_tree(source_path)):
                if module.split(".")[0] in DELETED_ROOT_MODULES:
                    test_violations.append(
                        f"{source_path.relative_to(ROOT)} imports {module}"
                    )
        self.assertEqual(
            test_violations,
            [],
            "测试不得导入已删除的历史入口: " + "; ".join(test_violations),
        )

    def test_gui_data_pages_do_not_access_storage_implementations(self):
        sources = (
            ROOT / "presentation" / "qt" / "test_configuration_host.py",
            ROOT / "presentation" / "qt" / "config_projection.py",
            ROOT / "presentation" / "qt" / "history_view_model.py",
        )
        forbidden_imports = ("infrastructure", "result_storage", "json_result_repository")
        forbidden_calls = {
            "open",
            "glob",
            "stat",
            "unlink",
            "copy2",
            "mkdir",
            "rmtree",
        }
        violations = []
        for source in sources:
            tree = _tree(source)
            for module, _alias, _name in _imported_modules(tree):
                if any(module == root or module.startswith(root + ".") for root in forbidden_imports):
                    violations.append(f"{source.relative_to(ROOT)} imports {module}")
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in forbidden_calls:
                        violations.append(f"{source.relative_to(ROOT)} calls {node.func.attr}")
        self.assertEqual(violations, [], "; ".join(violations))

    def test_gui_history_browsing_depends_only_on_the_read_only_history_port(self):
        source_path = ROOT / "infrastructure" / "gui_data_service.py"
        source = source_path.read_text(encoding="utf-8-sig")
        modules = {module for module, _alias, _name in _imported_modules(_tree(source_path))}
        self.assertNotIn(
            "infrastructure.persistence.result_repository",
            modules,
            "历史查看/导出不得复用正式测量结果仓储",
        )
        self.assertIn("application.ports.run_history", modules)
        self.assertNotIn(
            "application.ports.result_history",
            modules,
            "旧全局历史端口已退役，历史查看只读运行目录结果",
        )
        self.assertNotIn("latest_path(", source)
        self.assertNotIn("FileMeasurementResultRepository", source)

    def test_gui_composition_does_not_inject_measurement_result_repository(self):
        source_path = ROOT / "app" / "qt_composition.py"
        source = source_path.read_text(encoding="utf-8-sig")
        modules = {module for module, _alias, _name in _imported_modules(_tree(source_path))}
        self.assertNotIn("infrastructure.persistence.result_repository", modules)
        self.assertIn("FileRunHistoryRepository", source)
        self.assertNotIn("FileResultHistoryRepository", source)

    def test_gui_history_browsing_uses_the_run_history_port(self):
        """步骤 D3：历史浏览以运行目录历史为首选来源，仍只依赖只读端口。"""
        source_path = ROOT / "infrastructure" / "gui_data_service.py"
        modules = {module for module, _alias, _name in _imported_modules(_tree(source_path))}
        self.assertIn("application.ports.run_history", modules)
        self.assertNotIn("infrastructure.persistence.run_repository", modules)
        composition = (ROOT / "app" / "qt_composition.py").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("FileRunHistoryRepository", composition)

    def test_formal_input_reader_has_no_implicit_result_lookup(self):
        source = (
            ROOT / "application" / "inputs" / "result_input_reader.py"
        ).read_text(encoding="utf-8-sig")
        self.assertNotIn("latest_path", source)
        self.assertNotIn("legacy_path", source)
        port = (
            ROOT / "application" / "ports" / "result_input_reader.py"
        ).read_text(encoding="utf-8-sig")
        self.assertNotIn(
            "path: PathLike | None",
            port,
            "正式输入端口不得声明可省略的路径参数",
        )

    def test_result_query_port_has_no_implicit_latest_result_entry(self):
        """步骤 22：正式测量输入只能显式选择，查询端口不再提供“最新结果”。

        删除该入口后，页面与用例必须先通过 ``list_results()`` 拿到明确标识，
        或者由用户经文件选择器给出阶段目录路径；任何“自动取最新”的读取都会
        在静态门禁或 ``test_compatibility_deletion_conditions`` 中失败。
        """
        from application.ports.gui_data_service import ResultQueryPort

        self.assertFalse(hasattr(ResultQueryPort, "latest_result"))
        for relative in (
            ("application", "ports", "gui_data_service.py"),
            ("infrastructure", "gui_data_service.py"),
        ):
            source = (ROOT.joinpath(*relative)).read_text(encoding="utf-8-sig")
            with self.subTest(module="/".join(relative)):
                self.assertNotIn("def latest_result", source)
                self.assertNotIn(".latest_result(", source)

    def test_history_port_exposes_result_ids_instead_of_paths(self):
        source = (
            ROOT / "application" / "ports" / "run_history.py"
        ).read_text(encoding="utf-8-sig")
        self.assertNotIn("-> Path", source)
        self.assertNotIn("PathLike", source)
        self.assertIn("result_id: str", source)
        self.assertFalse(
            (ROOT / "application" / "ports" / "result_history.py").exists(),
            "旧全局历史端口已在步骤 6 退役",
        )

    def test_gui_result_dto_does_not_expose_paths(self):
        source = ROOT / "application" / "ports" / "gui_data_service.py"
        tree = _tree(source)
        annotated = {
            node.target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
        }
        self.assertNotIn("path", annotated)
        self.assertNotIn("file_path", annotated)

    def test_main_window_does_not_assemble_storage_implementations(self):
        tree = _tree(MAIN_WINDOW_SOURCE)
        modules = {module for module, _alias, _name in _imported_modules(tree)}
        self.assertFalse(any(module.startswith("infrastructure.persistence") for module in modules))
        self.assertFalse(any(module.startswith("infrastructure.config") for module in modules))

    def test_result_persistence_does_not_import_application_reader(self):
        source = ROOT / "infrastructure" / "persistence" / "json_result_repository.py"
        tree = _tree(source)
        modules = {module for module, _alias, _name in _imported_modules(tree)}
        self.assertNotIn("application.inputs.result_reading", modules)

    def test_measurement_pages_have_no_forbidden_architecture_dependencies(self):
        violations = []
        for source_path in PAGE_SOURCES:
            tree = _tree(source_path)
            for module, _alias, _name in _imported_modules(tree):
                if _module_has_forbidden_root(module, FORBIDDEN_PAGE_IMPORT_ROOTS):
                    violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
                if module == "app.gui_runtime" or module.startswith("app.gui_runtime."):
                    violations.append(f"{source_path.relative_to(ROOT)} imports {module}")
                if module.endswith("workers"):
                    violations.append(f"{source_path.relative_to(ROOT)} imports worker module {module}")
            violations.extend(
                f"{source_path.relative_to(ROOT)} constructs a measurement worker"
                for _ in _worker_construction_violations(tree)
            )
        self.assertEqual(violations, [], "测量页面存在禁止依赖: " + "; ".join(violations))

    def test_measurement_controller_has_no_implementation_dependencies(self):
        tree = _tree(CONTROLLER_SOURCE)
        violations = [
            f"{CONTROLLER_SOURCE.relative_to(ROOT)} imports {module}"
            for module, _alias, _name in _imported_modules(tree)
            if _module_has_forbidden_root(module, FORBIDDEN_CONTROLLER_IMPORT_ROOTS)
            or module == "instrument"
            or module.startswith("instrument.")
        ]
        self.assertEqual(violations, [], "controller 存在实现层依赖: " + "; ".join(violations))

    def test_main_window_does_not_directly_assemble_measurements(self):
        tree = _tree(MAIN_WINDOW_SOURCE)
        main_window = _main_window_class(tree)
        imported_aliases = {
            alias
            for module, alias, name in _imported_modules(tree)
            if module == "app.gui_runtime" and name in FORBIDDEN_MEASUREMENT_CALLS
        }
        runtime_module_aliases = {
            alias
            for module, alias, _name in _imported_modules(tree)
            if module == "app.gui_runtime"
        }
        forbidden_names = FORBIDDEN_MEASUREMENT_CALLS | imported_aliases
        calls = set()
        for node in ast.walk(main_window):
            if not isinstance(node, ast.Call):
                continue
            called = _called_name(node.func)
            if called in forbidden_names:
                calls.add(called)
            elif (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in runtime_module_aliases
                and node.func.attr in FORBIDDEN_MEASUREMENT_CALLS
            ):
                calls.add(f"{node.func.value.id}.{node.func.attr}")
        self.assertEqual(
            calls,
            set(),
            "MainWindow 不得直接调用 app.gui_runtime 测量组装函数: " + ", ".join(sorted(calls)),
        )

    def test_configuration_editing_talks_to_the_test_config_page_through_a_narrow_port(self):
        """D3：编辑控制器不读控件，只依赖配置页的五个窄接口。"""
        editing_source = ROOT / "presentation" / "qt" / "configuration_editing.py"
        source = editing_source.read_text(encoding="utf-8-sig")
        tree = _tree(editing_source)
        coordinator_source = COORDINATOR_SOURCE.read_text(encoding="utf-8-sig")
        for widget in (
            "driver_power_source_combo",
            "freq_start",
            "freq_stop",
            "freq_step",
            "freq_extra",
            "sg_address",
            "power_config_widgets",
            "power_assignment_widgets",
            "widget_host",
        ):
            self.assertNotIn(
                widget,
                source,
                f"配置编辑控制器不得引用控件 {widget}；配置页应通过窄端口交互",
            )
            self.assertNotIn(widget, coordinator_source, "协调器不得重新接管控件读取")

        # 协议只有一个定义；协调器仅再导入同一对象以保留既有公共 API。
        coordinator_tree = _tree(COORDINATOR_SOURCE)
        self.assertTrue(
            any(
                isinstance(node, ast.ImportFrom)
                and node.level == 1
                and node.module == "configuration_editing"
                and {"TestConfigurationPagePort", "PowerConfigurationPagePort"}
                <= {alias.name for alias in node.names}
                for node in ast.walk(coordinator_tree)
            ),
            "协调器必须从编辑控制器导入配置页端口，而不是保留第二套协议",
        )
        for widget in (
            "driver_power_source_combo",
            "freq_start",
            "freq_stop",
            "freq_step",
            "freq_extra",
            "sg_address",
            "power_config_widgets",
            "power_assignment_widgets",
            "widget_host",
        ):
            self.assertNotIn(
                widget,
                source,
                f"协调器不得引用控件 {widget}；配置页应通过 TestConfigurationPagePort 交互",
            )

        protocol = _class_node(tree, "TestConfigurationPagePort")
        members = {
            node.name for node in protocol.body if isinstance(node, ast.FunctionDef)
        }
        self.assertEqual(
            members,
            {"validate", "build_config", "apply_config", "set_run_status", "driver_mode_requested"},
            "配置页端口能力集合变化时必须同步更新协调器与页面，而不是放开断言",
        )
        page = _class_node(
            _tree(ROOT / "presentation" / "qt" / "test_configuration_host.py"),
            "TestConfigurationHost",
        )
        page_methods = {
            node.name for node in page.body if isinstance(node, ast.FunctionDef)
        }
        self.assertEqual(
            members - page_methods,
            set(),
            "TestConfigurationHost 必须实现配置页端口的全部能力",
        )

    def test_run_coordinator_requires_explicit_user_feedback_callbacks(self):
        """失败路径不允许静默：日志/告警/错误回调必须显式注入。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        init = next(
            node
            for node in coordinator.body
            if isinstance(node, ast.FunctionDef) and node.name == "__init__"
        )
        defaults = dict(zip((arg.arg for arg in init.args.kwonlyargs), init.args.kw_defaults))
        for name in ("log", "warn", "error"):
            self.assertIn(name, defaults, f"协调器缺少 {name} 回调参数")
            self.assertIsNone(
                defaults[name],
                f"{name} 必须由调用方注入，默认静默会让失败路径丢消息",
            )

    def test_main_window_measurement_state_writes_stay_within_legacy_baseline(self):
        writes = _main_window_measurement_writes(_tree(MAIN_WINDOW_SOURCE))
        added_writes = writes - LEGACY_MAIN_WINDOW_MEASUREMENT_WRITES
        self.assertEqual(
            added_writes,
            set(),
            "MainWindow 新增测量业务状态写入: " + ", ".join(sorted(added_writes)),
        )

    def test_configuration_and_run_state_have_one_owner_each(self):
        """D3/D4/D10：配置归编辑控制器，运行身份归会话状态，协调器只保留门面。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        editing = _class_node(
            _tree(ROOT / "presentation" / "qt" / "configuration_editing.py"),
            "ConfigurationEditingController",
        )
        run_state = _class_node(
            _tree(ROOT / "presentation" / "qt" / "run_session_state.py"),
            "RunSessionState",
        )
        run_owned = {"_prepared_run"}
        persistence_owned = {
            "config",
            "configuration_snapshots",
            "last_save_error",
            "last_load_error",
            "last_configuration_snapshot",
        }
        self.assertTrue(
            run_owned <= _self_attr_writes(run_state),
            "RunSessionState 必须唯一持有运行身份: "
            + ", ".join(sorted(run_owned - _self_attr_writes(run_state))),
        )
        self.assertTrue(
            persistence_owned <= _self_attr_writes(editing),
            "编辑控制器必须唯一持有配置草稿、持久化端口与错误状态: "
            + ", ".join(sorted(persistence_owned - _self_attr_writes(editing))),
        )
        properties: dict[str, list[ast.FunctionDef]] = {}
        for node in coordinator.body:
            if isinstance(node, ast.FunctionDef):
                properties.setdefault(node.name, []).append(node)
        for name in (
            "prepared_run",
            "background_run",
            "config",
            "test_config_page",
            "power_page",
            "configuration_editor",
            "configuration_snapshots",
            "last_save_error",
            "last_load_error",
            "last_configuration_snapshot",
        ):
            self.assertIn(name, properties, f"协调器必须保留 {name} 门面属性")
            self.assertTrue(
                any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    for definition in properties[name]
                    for decorator in definition.decorator_list
                ),
                f"协调器 {name} 必须通过属性转发，不能复制所有者状态",
            )
        window_writes = _self_attr_writes(_main_window_class(_tree(MAIN_WINDOW_SOURCE)))
        self.assertEqual(
            window_writes & (run_owned | persistence_owned),
            set(),
            "MainWindow 不得重新持有配置/持久化/运行/端口状态: "
            + ", ".join(sorted(window_writes & (run_owned | persistence_owned))),
        )

    def test_measurement_facade_has_one_owner_and_no_duplicated_state(self):
        """D10：协调器装配唯一门面；门面只转接，不复制运行、端口或仿真上下文。"""
        facade = _class_node(
            _tree(ROOT / "presentation" / "qt" / "measurement_session.py"),
            "MeasurementSession",
        )
        writes = _self_attr_writes(facade)
        self.assertTrue(
            {
                "_host",
                "_simulation",
                "_controller",
                "_config_path_provider",
                "_stage_result_adoption_factory",
            }
            <= writes
        )
        forbidden = {"prepared_run", "background_run", "instrument_ctrl", "_simulated_run"}
        self.assertEqual(writes & forbidden, set())
        coordinator_source = (
            ROOT / "presentation" / "qt" / "application_coordinator.py"
        ).read_text(encoding="utf-8-sig")
        self.assertIn("self._measurement_session = MeasurementSession(", coordinator_source)
        self.assertNotIn("self._stage_result_adoption_factory =", coordinator_source)

        page_paths = (
            "presentation/qt/main_window.py",
            "presentation/qt/quick/workspace.py",
            "presentation/qt/quick/measurement_session.py",
            "presentation/qt/quick/configuration_window.py",
            "presentation/qt/configuration_snapshot_actions.py",
        )
        bypasses = {
            "prepared_run",
            "is_mock_mode",
            "amplifier_driver_mode",
            "is_simulated_run_active",
            "current_run_id",
            "current_result_paths",
            "current_result_query",
            "resolve_measurement_session",
            "measurement_session_ready",
            "measurement_entry_message",
            "release_port_after_measurement",
            "measurement_stage_start_reason",
            "archival_location",
            "adopt_external_stage_result",
            "run_status_text",
            "measurement_config_path",
            "run_repository",
        }
        for relative in page_paths:
            for node in ast.walk(_tree(ROOT / relative)):
                if not isinstance(node, ast.Attribute) or node.attr not in bypasses:
                    continue
                if node.attr != "run_repository" and not (
                    isinstance(node.value, ast.Attribute)
                    and node.value.attr == "coordinator"
                ):
                    continue
                self.fail(f"{relative}:{node.lineno} 绕过测量门面读取 {node.attr}")

    def test_run_session_identity_has_one_state_owner(self):
        """D5：pending 与所有权集中登记；协调器只保留转发和事务编排。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        state_source = ROOT / "presentation" / "qt" / "run_session_state.py"
        state = _class_node(_tree(state_source), "RunSessionState")
        state_fields = {
            node.target.id
            for node in state.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
        }
        identity_fields = {
            "_prepared_run",
            "_background_run",
            "_pending_run",
            "_pending_run_created_here",
            "_saved_configuration_pending",
            "_reconnecting",
            "_connection_cancelling",
        }
        self.assertTrue(
            identity_fields <= state_fields,
            "运行会话状态对象必须集中持有身份、所有权与最终化标志",
        )
        # 兼容属性本身会转发同名私有字段；只检查实际业务方法，排除 property/setter。
        business_methods = ast.ClassDef(
            name="ApplicationCoordinatorBusinessMethods",
            bases=[],
            keywords=[],
            body=[
                node
                for node in coordinator.body
                if not isinstance(node, ast.FunctionDef)
                or not any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    or isinstance(decorator, ast.Attribute)
                    and decorator.attr in {"getter", "setter", "deleter"}
                    for decorator in node.decorator_list
                )
            ],
            decorator_list=[],
        )
        coordinator_writes = _self_attr_writes(business_methods)
        self.assertEqual(
            coordinator_writes & identity_fields,
            set(),
            "协调器不得在状态对象之外复制运行会话字段",
        )
        self.assertIn("_run_session", coordinator_writes)
        self.assertTrue(
            {
                "register_pending",
                "commit_pending",
                "clear_pending",
                "restore_identity",
                "clear_identity",
            }
            <= {node.name for node in state.body if isinstance(node, ast.FunctionDef)},
            "状态对象必须提供成对登记、提交、补偿与身份清除操作",
        )
        for module, _alias, _name in _imported_modules(_tree(state_source)):
            self.assertFalse(
                _module_has_forbidden_root(
                    module, {"PySide6", "qt", "application", "domain", "instrument", "app"}
                ),
                f"纯运行状态对象不得依赖 {module}",
            )

    def test_instrument_ports_have_one_manager_owner(self):
        """D6：协调器只转发端口门面，当前引用与未决清单由管理器唯一持有。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        manager_source = ROOT / "presentation" / "qt" / "instrument_port_lifecycle.py"
        manager = _class_node(_tree(manager_source), "InstrumentPortManager")
        port_fields = {"_instrument_ctrl", "_unreleased_ports"}
        self.assertTrue(
            port_fields <= _self_attr_writes(manager),
            "仪器端口管理器必须唯一持有当前端口与未决清理清单",
        )
        business_methods = ast.ClassDef(
            name="ApplicationCoordinatorPortBusinessMethods",
            bases=[],
            keywords=[],
            body=[
                node
                for node in coordinator.body
                if not isinstance(node, ast.FunctionDef)
                or not any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    or isinstance(decorator, ast.Attribute)
                    and decorator.attr in {"getter", "setter", "deleter"}
                    for decorator in node.decorator_list
                )
            ],
            decorator_list=[],
        )
        self.assertEqual(
            _self_attr_writes(business_methods) & port_fields,
            set(),
            "协调器不得复制仪器端口管理器拥有的字段",
        )
        self.assertIn("_instrument_ports", _self_attr_writes(business_methods))
        properties: dict[str, list[ast.FunctionDef]] = {}
        for node in coordinator.body:
            if isinstance(node, ast.FunctionDef):
                properties.setdefault(node.name, []).append(node)
        for name in ("instrument_ctrl", "_unreleased_ports"):
            self.assertIn(name, properties, f"协调器必须保留 {name} 兼容门面")
            self.assertTrue(
                any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    for definition in properties[name]
                    for decorator in definition.decorator_list
                ),
                f"协调器 {name} 必须通过属性转发，不能复制端口状态",
            )
        for module, _alias, _name in _imported_modules(_tree(manager_source)):
            self.assertFalse(
                _module_has_forbidden_root(
                    module, {"PySide6", "qt", "application", "domain", "instrument", "app"}
                ),
                f"端口管理器不得依赖 {module}",
            )

    def test_instrument_workers_have_one_manager_owner(self):
        """D7：线程、binding 与清理状态归管理器；协调器只保留兼容门面和事务回调。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        manager_source = ROOT / "presentation" / "qt" / "instrument_worker_manager.py"
        manager = _class_node(_tree(manager_source), "InstrumentWorkerManager")
        worker_fields = {
            "_connection_worker",
            "_connection_thread_lifecycle",
            "_connection_cleanup",
            "_connection_cleanup_pending",
            "_connection_shutdown_requested",
            "_recovery_worker",
            "_recovery_lifecycle",
            "_recovery_error",
            "_recovery_succeeded",
        }
        self.assertTrue(
            worker_fields <= _self_attr_writes(manager),
            "worker 管理器必须唯一持有线程、binding 与清理状态: "
            + ", ".join(sorted(worker_fields - _self_attr_writes(manager))),
        )
        business_methods = ast.ClassDef(
            name="ApplicationCoordinatorWorkerBusinessMethods",
            bases=[],
            keywords=[],
            body=[
                node
                for node in coordinator.body
                if not isinstance(node, ast.FunctionDef)
                or not any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    or isinstance(decorator, ast.Attribute)
                    and decorator.attr in {"getter", "setter", "deleter"}
                    for decorator in node.decorator_list
                )
            ],
            decorator_list=[],
        )
        coordinator_writes = _self_attr_writes(business_methods)
        self.assertEqual(
            coordinator_writes & worker_fields,
            set(),
            "协调器不得复制 worker 管理器拥有的字段",
        )
        self.assertIn("_instrument_workers", coordinator_writes)
        properties: dict[str, list[ast.FunctionDef]] = {}
        for node in coordinator.body:
            if isinstance(node, ast.FunctionDef):
                properties.setdefault(node.name, []).append(node)
        for name in (
            "instrument_worker",
            "_instrument_worker_factory",
            "_instrument_recovery_worker_factory",
            "_connection_thread_lifecycle",
            "_connection_cleanup",
            "_connection_cleanup_pending",
            "instrument_recovery_worker",
        ):
            self.assertIn(name, properties, f"协调器必须保留 {name} 兼容门面")
            self.assertTrue(
                any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    for definition in properties[name]
                    for decorator in definition.decorator_list
                ),
                f"协调器 {name} 必须通过属性转发，不能复制 worker 状态",
            )
        manager_modules = set(dependency_imports_in_tree(
            _tree(manager_source),
            manager_source,
            frozenset({
                "presentation.qt.run_flow_state",
                "presentation.qt.run_session_state",
                "presentation.qt.application_coordinator",
            }),
        ))
        self.assertEqual(manager_modules, set(), "worker 管理器不得依赖运行状态或协调器")

    def test_instrument_resource_transactions_have_one_session_owner(self):
        """D10：协调器只转发仪器资源事务，不保留第二套安全分支或状态。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        session_source = ROOT / "presentation" / "qt" / "instrument_session.py"
        session = _class_node(_tree(session_source), "InstrumentSession")
        writes = _self_attr_writes(session)
        self.assertTrue(
            {"_ports", "_workers", "_session", "_controller"} <= writes,
            "仪器会话必须显式持有端口、worker、运行会话与测量 controller",
        )
        session_methods = {node.name for node in session.body if isinstance(node, ast.FunctionDef)}
        self.assertIn("detach_measurement_port", session_methods)
        self.assertEqual(
            writes
            & {
                "_instrument_ctrl",
                "_unreleased_ports",
                "_connection_worker",
                "_recovery_worker",
                "_prepared_run",
                "_pending_run",
            },
            set(),
            "仪器会话不得复制端口、worker 或 pending 状态",
        )
        wrappers = {
            "accept_instrument_controller": "accept_instrument_controller",
            "release_instrument_port": "release_instrument_port",
            "release_instrument_for_new_run": "release_instrument_for_new_run",
            "_adopt_worker_unreleased_port": "adopt_worker_unreleased_port",
            "start_instrument_recovery": "start_instrument_recovery",
            "_on_instrument_recovery_finished": "on_instrument_recovery_finished",
            "retry_unreleased_ports": "retry_unreleased_ports",
            "_on_connection_worker_unreported": "on_connection_unreported",
        }
        coordinator_methods = {
            node.name: node for node in coordinator.body if isinstance(node, ast.FunctionDef)
        }
        for retired in (
            "_detach_measurement_port",
            "_apply_instrument_recovery_finished",
            "_forget_unreleased_port",
            "_adopt_worker_port",
        ):
            self.assertNotIn(retired, coordinator_methods, f"无消费者的资源转发不得保留: {retired}")
        for wrapper_name, owner_name in wrappers.items():
            method = coordinator_methods[wrapper_name]
            body = method.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                body = body[1:]
            self.assertEqual(len(body), 1, f"{wrapper_name} 必须只保留单行事务转发")
            statement = body[0]
            call = statement.value if isinstance(statement, ast.Return) else statement
            if isinstance(call, ast.Expr):
                call = call.value
            self.assertIsInstance(call, ast.Call)
            self.assertEqual(ast.unparse(call.func), f"self._instrument_session.{owner_name}")
        modules = set(dependency_imports_in_tree(
            _tree(session_source),
            session_source,
            frozenset({"app", "instrument", "infrastructure", "domain", "application", "PySide6"}),
        ))
        self.assertEqual(modules, set(), "仪器资源会话不得创建硬件、仓储或 Qt 对象")

    def test_finalization_depends_on_narrow_configuration_and_preparation_ports(self):
        source = ROOT / "presentation" / "qt" / "run_finalization.py"
        transaction = _class_node(_tree(source), "RunFinalizationTransaction")
        writes = _self_attr_writes(transaction)
        self.assertTrue({"_configuration", "_run_preparation"} <= writes)
        host_attributes = {
            _dotted_name(node)
            for node in ast.walk(transaction)
            if isinstance(node, ast.Attribute)
        }
        for forbidden in (
            "self._host.config",
            "self._host._factories",
            "self._host.test_config_page",
            "self._host.configuration_editor",
            "self._host.save_configuration",
            "self._host._discard_pending_run",
        ):
            self.assertNotIn(forbidden, host_attributes)
        modules = set(dependency_imports_in_tree(
            _tree(source), source, frozenset({"PySide6", "app", "instrument", "infrastructure"})
        ))
        self.assertEqual(modules, set(), "最终化事务不得创建 Qt、硬件或仓储对象")

    def test_named_configuration_loading_is_owned_by_simulation_session(self):
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        coordinator_methods = {
            node.name: node for node in coordinator.body if isinstance(node, ast.FunctionDef)
        }
        load = coordinator_methods["load_named_configuration"]
        body = load.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]
        self.assertEqual(len(body), 1, "命名快照加载必须只保留仿真会话转发")
        statement = body[0]
        call = statement.value if isinstance(statement, ast.Return) else statement
        self.assertIsInstance(call, ast.Call)
        self.assertEqual(ast.unparse(call.func), "self._simulation.load_named_configuration")

        simulation = _class_node(
            _tree(ROOT / "presentation" / "qt" / "simulation_session.py"),
            "SimulationSession",
        )
        simulation_methods = {
            node.name for node in simulation.body if isinstance(node, ast.FunctionDef)
        }
        self.assertIn("load_named_configuration", simulation_methods)
        self.assertIn("on_named_configuration_loaded", simulation_methods)
        self.assertEqual(
            set(coordinator_methods)
            & {
                "_capture_simulated_commit_state",
                "_commit_simulated_run",
                "_rollback_simulated_commit",
                "_discard_simulated_assembly",
                "_session_abandon_blocker",
                "_refuse_session_abandon",
                "_save_configuration_for_finalize",
                "_release_previous_port_for_finalize",
                "_freeze_pending_run",
                "_formal_session_active",
                "_on_configuration_persisted",
                "_push_config_to_page",
            },
            set(),
            "协调器不得保留无消费者的仿真/最终化私有转发",
        )
        self.assertIn("formal_session_active", simulation_methods)
        transaction = _class_node(
            _tree(ROOT / "presentation" / "qt" / "run_finalization.py"),
            "RunFinalizationTransaction",
        )
        self.assertIn(
            "on_configuration_persisted",
            {node.name for node in transaction.body if isinstance(node, ast.FunctionDef)},
        )

    def test_formal_run_transaction_branches_have_one_owner(self):
        """D10：加载、连接校验与上下文复用归最终化事务，协调器不保留事务分支。"""
        coordinator = _class_node(_tree(COORDINATOR_SOURCE), "ApplicationCoordinator")
        transaction = _class_node(
            _tree(ROOT / "presentation" / "qt" / "run_finalization.py"),
            "RunFinalizationTransaction",
        )
        coordinator_methods = {node.name for node in coordinator.body if isinstance(node, ast.FunctionDef)}
        transaction_methods = {node.name for node in transaction.body if isinstance(node, ast.FunctionDef)}
        for name in ("_start_connection_worker", "_reusable_run_context", "_run_context_is_usable", "_start_reconnect"):
            self.assertNotIn(name, coordinator_methods)
            self.assertIn(name, transaction_methods)
        self.assertNotIn("_factories", _self_attr_writes(coordinator))
        for name in ("load_prepared_run", "connect_instruments"):
            self.assertIn(name, coordinator_methods)
            self.assertIn(name, transaction_methods)

    def test_simulation_session_does_not_access_pages_or_define_configuration_rules(self):
        source = (ROOT / "presentation" / "qt" / "simulation_session.py").read_text(
            encoding="utf-8-sig"
        )
        for forbidden in (
            "test_config_page", "power_page", "configuration_editor",
            "page.config", "set_run_status", "set_simulation_mode",
            "application.configuration_authoring",
        ):
            self.assertNotIn(forbidden, source)

    def test_main_window_cannot_create_runs_without_the_coordinator(self):
        tree = _tree(MAIN_WINDOW_SOURCE)
        modules = {module for module, _alias, _name in _imported_modules(tree)}
        self.assertNotIn("app.gui_runtime", modules)
        self.assertIn("presentation.qt.application_coordinator", modules)
        # 运行创建与加载均由最终化事务调用准备端口；协调器只保留公开门面。
        for source_path in (MAIN_WINDOW_SOURCE, ROOT / "presentation" / "qt" / "run_finalization.py"):
            calls = {
                _called_name(node.func)
                for node in ast.walk(_tree(source_path))
                if isinstance(node, ast.Call)
            }
            expected = {"load"}
            if source_path.name == "run_finalization.py":
                self.assertTrue(
                    expected <= calls,
                    "最终化事务必须承担创建/加载运行: " + ", ".join(sorted(expected - calls)),
                )
                self.assertIn("prepare", calls)
            else:
                self.assertEqual(
                    calls & expected,
                    set(),
                    "主窗口不得直接创建或加载运行: " + ", ".join(sorted(calls & expected)),
                )

    def test_main_window_does_not_construct_instrument_workers(self):
        tree = _tree(MAIN_WINDOW_SOURCE)
        self.assertEqual(
            _worker_construction_violations(tree),
            [],
            "仪器连接 worker 的构造属于协调器，主窗口只连接信号",
        )
        session_tree = _tree(ROOT / "presentation" / "qt" / "instrument_session.py")
        manager_tree = _tree(ROOT / "presentation" / "qt" / "instrument_worker_manager.py")
        # C4/D7/D10：worker 类型和连接工厂由 app 组合根注入，管理器创建线程；
        # 连接启动归最终化事务，恢复启动归仪器资源会话。
        session_calls = {
            _called_name(node.func)
            for node in ast.walk(session_tree)
            if isinstance(node, ast.Call)
        }
        finalization_calls = {
            _called_name(node.func)
            for node in ast.walk(_tree(ROOT / "presentation" / "qt" / "run_finalization.py"))
            if isinstance(node, ast.Call)
        }
        self.assertIn("start_connection", finalization_calls)
        self.assertIn("start_recovery", session_calls)
        manager_calls = {
            _called_name(node.func)
            for node in ast.walk(manager_tree)
            if isinstance(node, ast.Call)
        }
        self.assertIn("_connection_worker_factory", manager_calls)
        self.assertIn("_recovery_worker_factory", manager_calls)

    def test_integration_tests_do_not_import_private_doubles_from_other_tests(self):
        """共享替身只能来自 tests/support，不能依赖另一接线模块的私有实现。"""
        violations = []
        for path in (ROOT / "tests" / "integration").rglob("test_*.py"):
            violations.extend(_private_double_imports(path, _tree(path)))
        self.assertEqual(violations, [], "请将共享替身移到 tests/support：\n" + "\n".join(violations))

    def test_cleanup_order_gate_uses_calls_not_source_formatting(self):
        ordered = ast.parse(
            "def cleanup(self):\n"
            "    self.adopt()\n"
            "    take_port(worker)\n"
            "    cleanup()\n"
        ).body[0]
        reordered = ast.parse(
            "def cleanup(self):\n"
            "    cleanup()\n"
            "    self.adopt ( )\n"
            "    take_port( worker )\n"
        ).body[0]
        names = ("self.adopt", "take_port", "cleanup")
        self.assertEqual(_call_positions(ordered, names), sorted(_call_positions(ordered, names)))
        positions = _call_positions(reordered, names)
        self.assertNotEqual(positions, sorted(positions))

    def test_private_double_import_gate_resolves_all_import_forms(self):
        path = ROOT / "tests" / "integration" / "device_discovery" / "test_gate.py"
        forbidden = (
            "from tests.integration.test_other import Double",
            "import tests.integration.test_other",
            "from .test_other import Double",
            "from tests.integration import test_other",
            "from . import test_other",
            "from tests.integration.device_discovery import test_binding",
            "from . import test_binding",
        )
        allowed = (
            "from tests.support.gui_contract_doubles import Double",
            "from ..support import Double",
            "from tests.ui.test_gui_import import gui_dependencies_available",
        )
        for source in forbidden:
            with self.subTest(source=source):
                self.assertTrue(_private_double_imports(path, ast.parse(source)))
        for source in allowed:
            with self.subTest(source=source):
                self.assertEqual(_private_double_imports(path, ast.parse(source)), [])

    def test_history_pages_use_the_read_only_view_model(self):
        """步骤 11：历史列表/选中/已加载状态只在只读视图模型里。"""
        view_model_source = (
            ROOT / "presentation" / "qt" / "history_view_model.py"
        ).read_text(encoding="utf-8-sig")
        self.assertNotIn("PySide6", view_model_source)
        self.assertNotIn("infrastructure", view_model_source)

        cached_state = (
            "self._row_files =",
            "self.loaded_series =",
            "self.loaded_result =",
            "self.current_freq_index =",
            "self.frequency_list =",
        )
        for name in ("quick/history_session.py",):
            source = (ROOT / "presentation" / "qt" / name).read_text(
                encoding="utf-8-sig"
            )
            with self.subTest(module=name):
                self.assertIn("HistoryViewModel", source)
                for attribute in cached_state:
                    self.assertNotIn(
                        attribute,
                        source,
                        f"{name} 不得自己缓存历史列表/频率状态（归 HistoryViewModel）",
                    )
                self.assertNotIn("legacy_payload", source)

    def test_quick_history_session_only_builds_export_requests(self):
        """步骤 11 / H6：导出由 application 用例执行，Quick 历史会话只描述导出意图。"""
        source = (ROOT / "presentation" / "qt" / "quick" / "history_session.py").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("ExportRequest(", source)
        self.assertIn("ExportFormat", source)
        self.assertIn("self._runner.submit(", source)
        self.assertIn("exports.execute(request)", source)
        self.assertIn("request = ExportRequest(", source)
        self.assertIn("self._service_identity[2] is exports", source)
        self.assertIn("self.history.loaded is loaded", source)
        self.assertIn("_export_current", source)
        for direct_port_call in (
            "self.result_service",
            ".export_json(",
            ".export_csv(",
            ".export_report(",
            "export_json(source",
        ):
            self.assertNotIn(
                direct_port_call,
                source,
                "导出会话不得直接调用导出端口；必须构造 ExportRequest",
            )

    def test_quick_history_session_only_requests_reports_through_the_port(self):
        """步骤 8 / H6：报告只有一个应用层实现，Quick 历史会话只经历史运行端口定位。"""
        source = (ROOT / "presentation" / "qt" / "quick" / "history_session.py").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("report_for_result(", source)
        self.assertIn("self._runner.submit(", source)
        self.assertIn("exports.execute(request)", source)
        self.assertIn("ResultReportLocation", source)
        self.assertIn("self.history.loaded is loaded", source)
        self.assertIn("loaded.result_id", source)
        # “最新结果”与页面级报告服务都是步骤 8 删除的重复入口，不得重新引入。
        for removed_entry in (
            "latest_result",
            "load_latest",
            "report_service",
            "create_summary_report",
            "build_report_result",
        ):
            self.assertNotIn(
                removed_entry,
                source,
                "历史会话不得自己决定报告来源或复制报告生成规则",
            )

    def test_report_copies_are_rendered_from_the_archived_result_only(self):
        """步骤 8：报告副本只按归档结果契约渲染，不再有第二套报告适配器。"""
        source = (ROOT / "infrastructure" / "gui_data_service.py").read_text(
            encoding="utf-8-sig"
        )
        adapter = source[source.index("class ResultExportAdapter") :]
        # 报告输入由应用层构造：配置快照、测量时间、来源文件名都来自归档结果本身。
        self.assertIn("build_report_result(", adapter)
        self.assertNotIn("datetime.now(", adapter)
        self.assertNotIn("configuration=", adapter)
        # 页面级报告适配器与门面槽位已删除，不得重新装配。
        self.assertNotIn("class ReportAdapter", source)
        self.assertNotIn(
            "ReportPort",
            (ROOT / "application" / "ports" / "gui_data_service.py").read_text(
                encoding="utf-8-sig"
            ),
            "门面不得重新提供独立的报告端口",
        )
        composition = (ROOT / "app" / "qt_composition.py").read_text(
            encoding="utf-8-sig"
        )
        self.assertNotIn("ReportAdapter", composition)
        self.assertNotIn("reports=", composition)

    def test_export_use_case_lives_in_the_application_layer(self):
        source_path = ROOT / "application" / "export_service.py"
        self.assertTrue(source_path.is_file(), "缺少 application 导出用例")
        modules = {module for module, _alias, _name in _imported_modules(_tree(source_path))}
        roots = {module.split(".")[0] for module in modules}
        self.assertNotIn("infrastructure", roots)
        self.assertNotIn("PySide6", roots)
        self.assertIn("application.ports.gui_data_service", modules)
        self.assertIn("application.dto.export_requests", modules)

    def test_configuration_hosts_delegate_backfill_to_the_projection_module(self):
        """步骤 7 / 11 / 12 / H9b / H10：配置宿主与共享会话只经表单 Adapter 回填。"""
        page_source = (ROOT / "presentation" / "qt" / "test_configuration_host.py").read_text(
            encoding="utf-8-sig"
        )
        test_session_source = (
            ROOT / "presentation" / "qt" / "quick" / "test_edit_session.py"
        ).read_text(encoding="utf-8-sig")
        host_source = (
            ROOT / "presentation" / "qt" / "power_configuration_host.py"
        ).read_text(encoding="utf-8-sig")
        session_source = (
            ROOT / "presentation" / "qt" / "quick" / "power_edit_session.py"
        ).read_text(encoding="utf-8-sig")
        adapter_source = (
            ROOT / "presentation" / "qt" / "config_form_adapter.py"
        ).read_text(encoding="utf-8-sig")
        self.assertIn("TestConfigurationHost", page_source)
        self.assertIn("TestEditSession", page_source)
        self.assertIn("apply_configuration(", test_session_source)
        self.assertIn("apply_power_configuration(", session_source)
        self.assertIn("class PowerConfigurationHost", host_source)
        self.assertIn("PowerEditSession", host_source)
        for source in (page_source, test_session_source, host_source, session_source):
            self.assertNotIn("project_authoring_config(", source)
            self.assertNotIn("project_power_config(", source)
        self.assertIn("project_authoring_config(", adapter_source)
        self.assertIn("project_power_config(", adapter_source)
        self.assertNotIn(
            "supplies=",
            adapter_source,
            "投影不再接收或转发旧固定分配参数",
        )
        tree = _tree(ROOT / "presentation" / "qt" / "power_configuration_host.py")
        host = _class_node(tree, "PowerConfigurationHost")
        host_methods = {
            node.name for node in host.body if isinstance(node, ast.FunctionDef)
        }
        for helper in (
            "_reset_control_widgets",
            "_apply_instrument_widgets",
            "_apply_test_parameter_widgets",
            "_apply_power_supply_widgets",
            "_apply_channel_widgets",
            "_apply_power_assignment_widgets",
            "_text_or_empty",
            "_bool_or_default",
            "_number_or_none",
            "_set_combo",
            "_select_supply",
            "_supply_options",
        ):
            self.assertNotIn(
                helper,
                host_methods,
                f"逐字段回填规则必须留在 config_projection，不得回到 {helper}",
            )

    def test_production_routing_never_reads_legacy_assignments(self):
        """旧 ``supplies`` 表只属于读取/迁移边界，生产路由不得再把它当来源。"""
        offenders = []
        for relative in (
            "domain/configuration/rules.py",
            "instrument/power_routing.py",
            "instrument/assembly_plan.py",
            "application/configuration_draft.py",
            "app/run_context.py",
            "presentation/qt/config_form_state.py",
            "presentation/qt/config_form_adapter.py",
            "presentation/qt/config_projection.py",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8-sig")
            for token in ('.get("supplies")', "['supplies']", '["supplies"]'):
                if token in source:
                    offenders.append(f"{relative}: {token}")
        self.assertEqual(
            offenders,
            [],
            "生产路由/UI 不得读取旧固定分配表: " + ", ".join(offenders),
        )

    def test_production_sources_have_no_placeholder_text(self):
        """源码注释/文档不得以占位问号代替说明（回填被截断时能立刻发现）。"""
        offenders = []
        for source_path in _production_sources():
            if "????" in source_path.read_text(encoding="utf-8-sig"):
                offenders.append(str(source_path.relative_to(ROOT)))
        self.assertEqual(
            offenders,
            [],
            "生产源码出现占位问号文本，说明注释或文档被截断: " + ", ".join(offenders),
        )




# 技术债步骤 13 的单位边界：dBm↔W、%↔比值的换算与线缆字段名都归测量值对象所有。
MEASUREMENT_VALUE_MODULE = ROOT / "domain" / "measurement" / "values.py"
CABLE_FIELD_NAMES = frozenset(
    {"cable1", "cable2", "cable3", "cable4", "total_path1", "total_path2"}
)


class MeasurementValueBoundaryTests(unittest.TestCase):
    """单位换算与线缆字段名只能出现在测量值对象里。"""

    def test_power_conversions_live_only_in_the_measurement_value_objects(self):
        offenders = []
        for path in _production_sources():
            if path == MEASUREMENT_VALUE_MODULE:
                continue
            for node in ast.walk(_tree(path)):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "log10"
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
                if (
                    isinstance(node, ast.BinOp)
                    and isinstance(node.op, ast.Pow)
                    and isinstance(node.left, ast.Constant)
                    and node.left.value == 10
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(
            offenders,
            [],
            "dBm↔W 换算只能出现在 domain/measurement/values.py: "
            + ", ".join(offenders),
        )

    def test_cable_field_names_are_confined_to_the_value_objects(self):
        offenders = []
        for path in _production_sources():
            if path == MEASUREMENT_VALUE_MODULE:
                continue
            for node in ast.walk(_tree(path)):
                if isinstance(node, ast.Constant) and node.value in CABLE_FIELD_NAMES:
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(
            offenders,
            [],
            "cable1 等线缆字段名只能出现在 domain/measurement/values.py: "
            + ", ".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()
