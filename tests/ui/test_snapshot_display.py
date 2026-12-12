"""快照时间格式化：UTC ISO 时间显示为本地时间，无法解析时保留原文。"""

import ast
import datetime
import unittest
from pathlib import Path

from presentation.qt.snapshot_display import format_saved_at
from tests.support.presentation_imports import import_targets


ROOT = Path(__file__).resolve().parents[2]
DISPLAY_PATTERN = "%Y-%m-%d %H:%M:%S"


def _expected(value):
    moment = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        return moment.strftime(DISPLAY_PATTERN)
    return moment.astimezone().strftime(DISPLAY_PATTERN)


class FormatSavedAtTests(unittest.TestCase):
    def test_z_suffix_is_read_as_utc_and_shown_in_local_time(self):
        value = "2026-11-14T02:00:00Z"

        self.assertEqual(format_saved_at(value), _expected(value))

    def test_explicit_offset_is_converted_to_local_time(self):
        value = "2026-11-14T02:00:00+08:00"

        self.assertEqual(format_saved_at(value), _expected(value))

    def test_time_without_zone_is_shown_unchanged(self):
        self.assertEqual(format_saved_at("2026-11-14T02:00:00"), "2026-11-14 02:00:00")

    def test_unparseable_time_is_kept_verbatim(self):
        self.assertEqual(format_saved_at("上次保存"), "上次保存")

    def test_empty_value_is_kept_verbatim(self):
        self.assertEqual(format_saved_at(""), "")

    def test_output_uses_a_fixed_second_precision_display(self):
        self.assertRegex(
            format_saved_at("2026-11-14T02:00:00Z"),
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$",
        )


class QuickSnapshotImportTests(unittest.TestCase):
    def test_quick_snapshot_does_not_import_the_widgets_dialog_for_formatting(self):
        targets = import_targets(
            ast.parse(
                (ROOT / "presentation" / "qt" / "quick" / "snapshot_adapters.py").read_text(
                    encoding="utf-8-sig"
                )
            ),
            "presentation.qt.quick.snapshot_adapters",
        )

        self.assertIn("presentation.qt.snapshot_display", targets)
        self.assertNotIn("presentation.qt.configuration_snapshot_dialog", targets)


if __name__ == "__main__":
    unittest.main()
