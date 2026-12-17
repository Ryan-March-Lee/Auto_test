"""PG-05 D0/D7：独立 QML 路径的宿主依赖门禁。

D0 把“独立 QML 窗口是否会连带加载 Widgets 宿主”固化成契约；D7 把基线清零：

- 静态：从独立窗口装配入口出发的**模块级**导入闭包不得指向 QWidget、QQuickWidget
  等 Widgets 宿主绑定；函数内惰性导入必须逐行登记调用条件，是否真的被触发由运行时判定；
- 运行时：在独立子进程里用生产装配 ``build_configuration_window`` 离屏装配窗口并走配置页
  导航，``sys.modules`` 实际加载的宿主模块必须为空；
- 基线只减不增：新增边必须失败并输出文件与行号。

```powershell
& $python -m unittest tests.ui.test_independent_path_dependencies -v
```
"""

from __future__ import annotations

import unittest
from pathlib import Path
import tempfile

from tests.support.independent_path_probe import (
    BASELINE_ROWS,
    LAZY_IMPORT_ROWS,
    RUNTIME_BASELINE,
    baseline_document,
    baseline_shape_errors,
    gate_failures,
    lazy_import_failures,
    lazy_registry_shape_errors,
    runtime_failures,
    scan,
)


class IndependentPathDependencyGateTests(unittest.TestCase):
    """静态闭包与惰性导入登记。"""

    def test_no_unregistered_host_edges_or_stale_baseline_rows(self):
        failures = gate_failures()
        self.assertEqual(
            failures,
            [],
            "独立 QML 路径新增了宿主依赖，或基线行对应的边已不存在；"
            "新增边按文件与行号定位，应删除依赖或在 "
            "tests/support/independent_path_probe.py 的 BASELINE_ROWS 登记删除步骤: "
            + "\n".join(failures),
        )

    def test_baseline_rows_record_module_edge_condition_and_removal_step(self):
        """清单核对：每行都有模块、边、种类、调用条件、符号与移除步骤。"""
        errors = baseline_shape_errors()
        self.assertEqual(errors, [], "D0 基线行缺字段: " + "; ".join(errors))

    def test_d7_baseline_is_cleared(self):
        """D7 收口：D0 基线清单行数为 0，静态与运行时都不再允许已知违规边。"""
        document = baseline_document()
        self.assertEqual(
            document["counts"],
            {"static": 0, "runtime": 0, "lazy": len(LAZY_IMPORT_ROWS)},
            "D7 收口后静态/运行时基线必须清零: " + repr(document["counts"]),
        )
        self.assertEqual(BASELINE_ROWS, ())
        self.assertEqual(RUNTIME_BASELINE, ())

    def test_lazy_host_imports_are_registered_with_call_conditions(self):
        """清单核对：函数内惰性导入登记表的调用点与调用条件逐行成立。"""
        errors = lazy_registry_shape_errors()
        self.assertEqual(errors, [], "惰性导入登记行缺字段: " + "; ".join(errors))
        failures = lazy_import_failures()
        self.assertEqual(
            failures,
            [],
            "存在未登记的惰性宿主导入，或登记行的调用点已失效；"
            "按文件与行号定位，并在 LAZY_IMPORT_ROWS 更新调用条件: "
            + "\n".join(failures),
        )
        _, lazy_edges = scan()
        self.assertEqual(
            lazy_edges,
            [],
            "独立路径闭包里出现指向已知宿主的函数内导入: "
            + "; ".join(edge.target for edge in lazy_edges),
        )


class IndependentPathRuntimeTests(unittest.TestCase):
    """独立进程实际装配窗口后检查 ``sys.modules``。"""

    def test_runtime_assembly_loads_only_registered_host_modules(self):
        failures = runtime_failures()
        self.assertEqual(
            failures,
            [],
            "独立进程加载了未登记宿主模块，或运行时基线行已失效: "
            + "; ".join(failures),
        )


class InjectedEdgeNegativeTests(unittest.TestCase):
    """反证：注入了新的 ``quick -> QtWidgets`` 模块级边时门禁必须失败。"""

    _HOST_MODULE = "from PySide6.QtQuickWidgets import QQuickWidget\n"
    _INJECTED_MODULE = (
        "from .legacy_host import LegacyHost\n"
        "from PySide6.QtWidgets import QWidget\n"
    )

    def _synthetic_quick_package(self, root: Path) -> str:
        package = root / "presentation" / "qt" / "quick"
        package.mkdir(parents=True)
        for directory in (root / "presentation", root / "presentation" / "qt"):
            (directory / "__init__.py").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "legacy_host.py").write_text(self._HOST_MODULE, encoding="utf-8")
        (package / "workspace.py").write_text(self._INJECTED_MODULE, encoding="utf-8")
        return "presentation.qt.quick.workspace"

    def test_injected_edge_fails_with_file_and_line_then_real_gate_recovers(self):
        entry = "presentation.qt.quick.workspace"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._synthetic_quick_package(root)
            module_edges, lazy_edges = scan(root, (entry,))
            failures = gate_failures((module_edges, lazy_edges), baseline=())
        self.assertEqual(
            {edge.target for edge in module_edges},
            {"PySide6.QtQuickWidgets", "PySide6.QtWidgets", "presentation.qt.quick.legacy_host"},
        )
        joined = "\n".join(failures)
        self.assertIn(
            "presentation/qt/quick/workspace.py:2",
            joined,
            "门禁必须把新增边定位到文件与行号: " + joined,
        )
        self.assertIn("PySide6.QtWidgets", joined)
        # 撤销注入后，真实仓库的基线仍然成立。
        self.assertEqual(
            gate_failures(),
            [],
            "夹具注入出现在临时目录内，不得影响真实仓库的门禁结果",
        )


if __name__ == "__main__":
    unittest.main()
