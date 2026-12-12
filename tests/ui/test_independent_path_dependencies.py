"""PG-05 D0：独立 QML 路径的宿主依赖门禁。

D0 把“独立 QML 窗口是否会连带加载 Widgets 宿主”固化成契约：

- 静态：从独立窗口装配入口出发的**模块级**导入闭包不得新增指向 QWidget、
  QQuickWidget、QuickHost 或页面装配的边；函数内惰性导入登记在基线里，是否真的
  被触发由运行时判定；
- 运行时：在独立子进程里离屏装配窗口，``sys.modules`` 实际加载的宿主模块必须与
  运行时基线一致；
- 基线只减不增：新增边必须失败并输出文件与行号；边消失后必须删除对应基线行。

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
    baseline_shape_errors,
    gate_failures,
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

    def test_lazy_edges_match_their_registered_call_conditions(self):
        """惰性导入不进入静态闭包，但登记过的调用条件必须与当前源码一致。"""
        _, lazy_edges = scan()
        declared = {
            (row.module, row.edge): row.call_condition
            for row in BASELINE_ROWS
            if row.kind == "lazy"
        }
        actual = {
            (edge.module, edge.target): edge.call_condition for edge in lazy_edges
        }
        self.assertEqual(
            actual,
            declared,
            "函数内惰性导入的调用条件与 D0 基线不一致；改函数名或移动导入时必须"
            "在同一步更新基线",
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
        "from .host import QuickHost\n"
        "from PySide6.QtWidgets import QWidget\n"
    )

    def _synthetic_quick_package(self, root: Path) -> str:
        package = root / "presentation" / "qt" / "quick"
        package.mkdir(parents=True)
        for directory in (root / "presentation", root / "presentation" / "qt"):
            (directory / "__init__.py").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "host.py").write_text(self._HOST_MODULE, encoding="utf-8")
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
            {"PySide6.QtQuickWidgets", "PySide6.QtWidgets", "presentation.qt.quick.host"},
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
