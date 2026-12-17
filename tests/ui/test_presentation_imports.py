"""表现层导入闭包解析器的直接用例。

PG-05 的阶段门禁依赖这份解析器：它必须把 ``from 包 import 子模块``、相对导入和
别名都解析成真实模块名，否则违规边会被静默跳过。
"""

import ast
import unittest
from pathlib import Path

from tests.support.presentation_imports import (
    ROOT,
    import_targets,
    module_file,
    presentation_closure,
)

QUICK_MODULE = "presentation.qt.quick.test_edit_session"


class ImportTargetTests(unittest.TestCase):
    def test_absolute_package_submodule_form_is_resolved(self):
        """`from 包 import 子模块` 曾因包名解析抛出 IndexError 被整条跳过。"""
        tree = ast.parse("from presentation.qt import configuration_fields\n")

        targets = import_targets(tree, QUICK_MODULE)

        self.assertIn("presentation.qt", targets)
        self.assertIn("presentation.qt.configuration_fields", targets)

    def test_absolute_package_submodule_with_alias_is_resolved(self):
        tree = ast.parse(
            "from presentation.qt import power_form_state as state\n"
        )

        targets = import_targets(tree, QUICK_MODULE)

        self.assertIn("presentation.qt.power_form_state", targets)

    def test_relative_import_uses_the_module_package_not_a_guessed_prefix(self):
        tree = ast.parse("from .. import pages\nfrom ..pages import binding\n")

        targets = import_targets(tree, QUICK_MODULE)

        self.assertIn("presentation.qt", targets)
        self.assertIn("presentation.qt.pages", targets)
        self.assertIn("presentation.qt.pages.binding", targets)

    def test_relative_parent_level_is_derived_from_the_module(self):
        tree = ast.parse("from ..pages import PageControllerBindingMixin\n")

        targets = import_targets(tree, "presentation.qt.quick.measurement_session")

        self.assertIn("presentation.qt.pages", targets)

    def test_plain_imports_are_filtered_to_the_presentation_package(self):
        """闭包只关心表现层内部边；第三方包不进入目标列表。"""
        tree = ast.parse("import matplotlib.figure\nimport presentation.qt.theme\n")

        targets = import_targets(tree, QUICK_MODULE)

        self.assertEqual(targets, ["presentation.qt.theme"])

    def test_identical_targets_are_only_resolved_when_a_module_exists(self):
        self.assertIsNotNone(module_file("presentation.qt.pages"))
        self.assertIsNone(module_file("presentation.qt.pages.PageControllerBindingMixin"))


class ClosureTests(unittest.TestCase):
    def test_closure_follows_a_forbidden_edge_to_the_widget_container(self):
        """闭包沿相对导入继续走，能把“独立入口到达 Widgets 宿主”报出来。"""
        closure = presentation_closure(
            ROOT / "presentation" / "qt" / "quick" / "test_edit_session.py",
            QUICK_MODULE,
        )

        self.assertIn("presentation.qt.configuration_fields", closure)
        self.assertNotIn("presentation.qt.test_configuration_host", closure)
        self.assertNotIn("presentation.qt.quick.configuration_form", closure)

    def test_closure_reaches_widgets_when_the_entry_really_imports_them(self):
        """反向验证：混合测试配置宿主的导入闭包必须列出共享会话与 QML 宿主模块。"""
        closure = presentation_closure(
            ROOT / "presentation" / "qt" / "test_configuration_host.py",
            "presentation.qt.test_configuration_host",
        )

        self.assertIn("presentation.qt.test_configuration_host", closure)
        self.assertIn("presentation.qt.quick.test_edit_session", closure)
        self.assertIn("presentation.qt.quick.host", closure)
        self.assertIn("presentation.qt.config_form_bindings", closure)


if __name__ == "__main__":
    unittest.main()
