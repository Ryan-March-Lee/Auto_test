"""加载数据模型：来源定义、来源文案与 tooltip（纯函数，不建窗口）。"""

import unittest

from presentation.qt.load_target_model import (
    LoadTarget,
    load_tooltip,
    selection_source_text,
)


class _Selection:
    def __init__(self, filename=None, created_at=None):
        self.filename = filename
        self.created_at = created_at


class SelectionSourceTextTests(unittest.TestCase):
    def test_filename_and_created_at_become_filename_plus_time(self):
        selection = _Selection("result.json", "2026-11-11T01:02:03+00:00")

        self.assertEqual(
            selection_source_text(selection),
            "result.json\n测量时间：2026-11-11T01:02:03+00:00",
        )

    def test_filename_without_time_is_one_line(self):
        self.assertEqual(selection_source_text(_Selection("result.json")), "result.json")

    def test_blank_created_at_is_ignored(self):
        self.assertEqual(
            selection_source_text(_Selection("result.json", "   ")), "result.json"
        )

    def test_blank_filename_has_no_source_text(self):
        self.assertIsNone(selection_source_text(_Selection("  ", "2026-11-11")))

    def test_missing_selection_has_no_source_text(self):
        self.assertIsNone(selection_source_text(None))

    def test_object_without_filename_attribute_has_no_source_text(self):
        self.assertIsNone(selection_source_text(object()))

    def test_non_string_filename_has_no_source_text(self):
        self.assertIsNone(selection_source_text(_Selection(filename=42)))


class LoadTooltipTests(unittest.TestCase):
    def test_tooltip_lists_each_target_and_marks_unselected_ones(self):
        text = load_tooltip(
            (
                LoadTarget("cable_loss", "线损数据", "loss.json\n测量时间：2026-11-11"),
                LoadTarget("driver_mapping", "驱放数据"),
            )
        )

        self.assertIn("加载数据", text)
        self.assertIn("线损数据：loss.json", text)
        self.assertIn("驱放数据：未选择", text)

    def test_blank_source_reads_as_unselected(self):
        text = load_tooltip((LoadTarget("driver_mapping", "驱放数据", "   "),))

        self.assertIn("驱放数据：未选择", text)

    def test_no_targets_keeps_the_heading(self):
        self.assertEqual(load_tooltip(()), "加载数据")


class LoadTargetTests(unittest.TestCase):
    def test_target_keeps_key_label_and_source(self):
        target = LoadTarget("cable_loss", "线损数据", "loss.json")

        self.assertEqual(target.key, "cable_loss")
        self.assertEqual(target.label, "线损数据")
        self.assertEqual(target.source, "loss.json")

    def test_blank_key_is_rejected(self):
        with self.assertRaises(ValueError):
            LoadTarget("  ", "线损数据")

    def test_blank_label_is_rejected(self):
        with self.assertRaises(ValueError):
            LoadTarget("cable_loss", "  ")

    def test_non_string_source_is_rejected(self):
        with self.assertRaises(TypeError):
            LoadTarget("cable_loss", "线损数据", 42)

    def test_no_source_is_allowed(self):
        self.assertIsNone(LoadTarget("driver_mapping", "驱放数据").source)


if __name__ == "__main__":
    unittest.main()
