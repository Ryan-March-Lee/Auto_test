"""连接图模型：图类型选择、构建与尺寸计算的直接用例。

图构建失败（可选依赖缺失、图工厂异常、未知图类型）时模型必须给出原因并返回空图，
由 Widgets 对话框与 Quick 浮层各自决定退化方式。
"""

import ast
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from matplotlib.figure import Figure

from presentation.qt.connection_diagram_model import (
    VIEW_ONLY_DIAGRAM_TITLES,
    VIEW_ONLY_DIAGRAM_TYPES,
    build_diagram,
    cable_loss_path2_diagram_type,
    dialog_size,
    driver_mapping_diagram_type,
    logger,
)
from tests.support.presentation_imports import import_targets


ROOT = Path(__file__).resolve().parents[2]


class _FigureSize:
    """只实现尺寸查询的最小替身，用于验证零宽度保护。"""

    def __init__(self, width, height):
        self._width = width
        self._height = height

    def get_figwidth(self):
        return self._width

    def get_figheight(self):
        return self._height


class BuildDiagramTests(unittest.TestCase):
    def test_unknown_diagram_type_is_reported_instead_of_drawn(self):
        figure, reason = build_diagram("不存在的图")

        self.assertIsNotNone(reason)
        self.assertIn("未知的连接图类型", reason)
        self.assertEqual(list(figure.axes), [])

    def test_render_failure_is_reported_instead_of_raised(self):
        from presentation.qt import connection_diagrams

        with patch.object(
            connection_diagrams.ConnectionDiagram,
            "create_amplifier_test",
            side_effect=RuntimeError("字体初始化失败"),
        ):
            figure, reason = build_diagram("amplifier_test")

        self.assertIsNotNone(reason)
        self.assertIn("连接图渲染失败", reason)
        self.assertIn("字体初始化失败", reason)
        self.assertEqual(list(figure.axes), [])

    def test_missing_optional_dependency_is_reported(self):
        with patch.dict(sys.modules, {"presentation.qt.connection_diagrams": None}):
            figure, reason = build_diagram("amplifier_test")

        self.assertIsNotNone(reason)
        self.assertIn("连接图功能未启用", reason)
        self.assertEqual(list(figure.axes), [])

    def test_successful_diagram_has_no_reason(self):
        figure, reason = build_diagram("amplifier_test")

        self.assertIsNone(reason)
        self.assertTrue(figure.axes)

    def test_combined_cable_loss_diagram_stacks_both_paths(self):
        for diagram_type, cables in (
            ("cable_loss_paths", ["线缆①", "线缆③", "线缆④", "线缆②"]),
            ("cable_loss_paths_no_driver", ["线缆①", "线缆④", "线缆②"]),
        ):
            with self.subTest(diagram_type=diagram_type):
                figure, reason = build_diagram(diagram_type)

                self.assertIsNone(reason)
                self.assertEqual(len(figure.axes), 2)
                self.assertIn("路径1", figure.axes[0].get_title())
                self.assertIn("路径2", figure.axes[1].get_title())
                labels = [text.get_text() for text in figure.axes[1].texts]
                self.assertEqual([label for label in labels if label.startswith("线缆")], cables)


class DialogSizeTests(unittest.TestCase):
    def test_width_is_fixed_and_height_follows_the_aspect_ratio(self):
        figure = Figure(figsize=(10, 2.5))

        width, height = dialog_size(figure)

        self.assertEqual(width, 920)
        self.assertEqual(height, int(920 * 2.5 / 10) + 78)

    def test_rounding_strategy_is_opt_in_for_the_mixed_wiring_host(self):
        """混合入口的确认窗一直四舍五入；默认策略保持其它宿主的截断行为。"""
        figure = Figure(figsize=(13, 3.2))

        self.assertEqual(dialog_size(figure)[1], int(920 * 3.2 / 13) + 78)
        self.assertEqual(
            dialog_size(figure, round_to_nearest=True)[1],
            round(920 * 3.2 / 13) + 78,
        )

    def test_short_figures_keep_the_minimum_height(self):
        figure = Figure(figsize=(10, 1))

        _, height = dialog_size(figure)

        self.assertEqual(height, 280)

    def test_tall_figures_are_capped_at_the_maximum_height(self):
        figure = Figure(figsize=(10, 8))

        _, height = dialog_size(figure)

        self.assertEqual(height, 640)

    def test_zero_width_falls_back_to_a_single_inch_width(self):
        _, height = dialog_size(_FigureSize(0, 2))

        self.assertEqual(height, 640)


class LoggerCategoryTests(unittest.TestCase):
    def test_diagnostics_keep_the_host_module_log_category(self):
        """抽取只换实现落点：现场排障仍按 connection_dialog 类别查日志。"""
        self.assertEqual(
            logger.name, "pa_auto_test.presentation.qt.connection_dialog"
        )


class DiagramTypeSelectionTests(unittest.TestCase):
    def test_view_only_types_are_the_read_only_previews(self):
        self.assertEqual(
            VIEW_ONLY_DIAGRAM_TYPES,
            frozenset({
                "cable_loss_paths",
                "cable_loss_paths_no_driver",
                "driver_mapping_view",
            }),
        )
        self.assertEqual(dict(VIEW_ONLY_DIAGRAM_TITLES), {
            "cable_loss_paths": "线损测量连接图",
            "cable_loss_paths_no_driver": "线损测量连接图",
            "driver_mapping_view": "驱动映射连接图",
        })

    def test_driver_mapping_view_and_confirmation_stay_distinct(self):
        self.assertEqual(driver_mapping_diagram_type(view_only=True), "driver_mapping_view")
        self.assertEqual(driver_mapping_diagram_type(), "driver_mapping")
        self.assertIn("driver_mapping_view", VIEW_ONLY_DIAGRAM_TYPES)
        self.assertNotIn("driver_mapping", VIEW_ONLY_DIAGRAM_TYPES)

    def test_path2_confirmation_and_preview_keep_their_no_driver_variants(self):
        cases = (
            (cable_loss_path2_diagram_type(True), "cable_loss_path2"),
            (cable_loss_path2_diagram_type(False), "cable_loss_path2_no_driver"),
            (cable_loss_path2_diagram_type(True, view_only=True), "cable_loss_paths"),
            (cable_loss_path2_diagram_type(False, view_only=True), "cable_loss_paths_no_driver"),
        )
        for actual, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(actual, expected)
                self.assertEqual(actual in VIEW_ONLY_DIAGRAM_TYPES, expected.startswith("cable_loss_paths"))


class QuickConsumerImportTests(unittest.TestCase):
    def _source(self, relative):
        return (ROOT / "presentation" / "qt" / relative).read_text(encoding="utf-8-sig")

    def _targets(self, relative):
        module = "presentation.qt." + relative.removesuffix(".py").replace("/", ".")
        return import_targets(ast.parse(self._source(relative)), module)

    def test_quick_measurement_session_does_not_import_the_widgets_dialog(self):
        targets = self._targets("quick/measurement_session.py")

        self.assertNotIn("presentation.qt.connection_dialog", targets)
        self.assertIn("presentation.qt.connection_diagram_model", targets)

    def test_quick_wiring_hosts_use_the_shared_model(self):
        for relative in ("quick/wiring.py", "quick/wiring_confirmation.py"):
            with self.subTest(module=relative):
                targets = self._targets(relative)

                self.assertNotIn("presentation.qt.connection_dialog", targets)
                self.assertIn("presentation.qt.connection_diagram_model", targets)

    def test_widgets_host_keeps_using_the_shared_model(self):
        targets = self._targets("connection_dialog.py")

        self.assertIn("presentation.qt.connection_diagram_model", targets)


if __name__ == "__main__":
    unittest.main()
