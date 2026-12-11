"""测试配置字段描述、输入范围与可见标签的直接用例。

字段标签与功率/步长范围已从 Quick 表单与 Widgets 控件中抽出到
:mod:`presentation.qt.configuration_fields`；这里覆盖公开常量本身、可见标签的单一
来源，以及独立编辑会话不再经由 Widgets 控件模块取得这些值。
"""

import ast
import re
import unittest

from presentation.qt.config_projection import POWER_SCAN_FIELDS
from presentation.qt.configuration_fields import (
    POWER_RANGE_DBM,
    POWER_STEP_RANGE_DB,
    SCAN_FIELDS,
    SCAN_FIELD_LABELS,
    TEST_FIELDS,
    TEST_FIELD_LABELS,
    form_field_labels,
)
from presentation.qt.quick.edit_fields import NumberField
from tests.support.presentation_imports import (
    ROOT,
    import_targets,
    presentation_closure,
)

QT_ROOT = ROOT / "presentation" / "qt"
QUICK_EDITOR = QT_ROOT / "quick" / "test_edit_session.py"
QUICK_EDITOR_MODULE = "presentation.qt.quick.test_edit_session"
#: 共享字段模块的落点：可见标签只允许在这里出现一次。
FIELD_SOURCE = QT_ROOT / "configuration_fields.py"
FORBIDDEN_IN_QUICK_EDITOR_CHAIN = {
    "presentation.qt.config_page_widgets",
    "presentation.qt.input_controls",
    "presentation.qt.quick.configuration_form",
}


class FieldDescriptionTests(unittest.TestCase):
    def test_test_fields_keep_their_operator_facing_text(self):
        self.assertEqual(
            dict(TEST_FIELDS),
            {
                "freq_start": "起始频率 (GHz)",
                "freq_step": "步长 (GHz)",
                "freq_stop": "终止频率 (GHz)",
                "freq_extra": "增补 (GHz)",
                "max_input_power": "DUT 最大输入功率 (dBm)",
                "driver_gain": "驱动功放预估增益 (dB)",
                "driver_max_input_power": "驱放最大输入功率 (dBm)",
            },
        )

    def test_scan_fields_keep_their_operator_facing_text(self):
        self.assertEqual(
            dict(SCAN_FIELDS),
            {
                "start_power": "起始功率 (dBm)",
                "step": "步长 (dB)",
                "stop_power": "终止功率 (dBm)",
            },
        )

    def test_scan_field_order_matches_the_projection_order(self):
        self.assertEqual(tuple(key for key, _label in SCAN_FIELDS), POWER_SCAN_FIELDS)


class VisibleLabelTests(unittest.TestCase):
    def test_visible_labels_keep_the_wording_the_forms_already_show(self):
        self.assertEqual(
            dict(TEST_FIELD_LABELS),
            {
                "freq_start": "起始频率 (GHz)",
                "freq_step": "步长 (GHz)",
                "freq_stop": "终止频率 (GHz)",
                "freq_extra": "增补 (GHz)",
                "max_input_power": "DUT最大输入功率 (dBm)",
                "driver_gain": "驱动功放预估增益 (dB)",
                "driver_max_input_power": "驱放最大输入功率 (dBm)",
            },
        )
        self.assertEqual(
            dict(SCAN_FIELD_LABELS),
            {
                "start_power": "起始功率 (dBm)",
                "step": "步长 (dB)",
                "stop_power": "终止功率 (dBm)",
            },
        )

    def test_message_and_form_wording_share_keys_and_differ_only_where_documented(self):
        self.assertEqual(tuple(dict(TEST_FIELDS)), tuple(dict(TEST_FIELD_LABELS)))
        self.assertEqual(tuple(dict(SCAN_FIELDS)), tuple(dict(SCAN_FIELD_LABELS)))

        messages = dict(TEST_FIELDS)
        labels = dict(TEST_FIELD_LABELS)
        diverged = {
            key: (messages[key], labels[key])
            for key in messages
            if messages[key] != labels[key]
        }
        self.assertEqual(
            diverged,
            {"max_input_power": ("DUT 最大输入功率 (dBm)", "DUT最大输入功率 (dBm)")},
            "报错称呼与表单标签的差异只是既有措辞，不能顺手统一",
        )

    def test_qml_bindings_and_form_read_the_shared_labels(self):
        for relative in ("quick/configuration_form.py", "quick/test_edit_session.py"):
            source = (QT_ROOT / relative).read_text(encoding="utf-8-sig")
            self.assertIn("form_field_labels", source)
            self.assertIn("def labels(self)", source)
        form = (QT_ROOT / "quick" / "TestConfigurationForm.qml").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("root.form.labels.", form)

    def test_qml_form_only_reads_labels_the_shared_module_provides(self):
        form = (QT_ROOT / "quick" / "TestConfigurationForm.qml").read_text(
            encoding="utf-8-sig"
        )
        referenced = set(re.findall(r"root\.form\.labels\.(\w+)", form))

        self.assertTrue(referenced, "表单应读取共享可见标签而不是自带字面量")
        self.assertLessEqual(referenced, set(form_field_labels()))

    def test_form_label_map_covers_both_field_sets(self):
        labels = form_field_labels()

        self.assertEqual(set(labels), set(dict(TEST_FIELD_LABELS)) | set(dict(SCAN_FIELD_LABELS)))
        self.assertEqual(len(labels), len(TEST_FIELD_LABELS) + len(SCAN_FIELD_LABELS))

    def test_visible_label_text_lives_only_in_the_shared_module(self):
        """Widgets 表单、计划行与 QML 都读共享标签；别处不该再抄一份可见文案。"""
        labels = [
            *dict(TEST_FIELD_LABELS).values(),
            *dict(SCAN_FIELD_LABELS).values(),
        ]
        offenders = []
        for label in labels:
            files = [
                path.relative_to(ROOT)
                for path in QT_ROOT.rglob("*")
                if path.suffix in {".py", ".qml"}
                and label in path.read_text(encoding="utf-8-sig")
            ]
            if files != [FIELD_SOURCE.relative_to(ROOT)]:
                offenders.append(f"{label} -> {files}")
        self.assertEqual(offenders, [])


class InputRangeTests(unittest.TestCase):
    def test_power_and_step_ranges_keep_their_boundaries(self):
        self.assertEqual(POWER_RANGE_DBM, (-50.0, 50.0))
        self.assertEqual(POWER_STEP_RANGE_DB, (0.1, 5.0))

    def test_shared_power_range_accepts_both_boundaries(self):
        for value in POWER_RANGE_DBM:
            with self.subTest(value=value):
                field = NumberField(*POWER_RANGE_DBM)
                field.setText(str(value))
                self.assertEqual(field.number(), value)

    def test_values_just_outside_the_shared_range_are_rejected(self):
        minimum, maximum = POWER_RANGE_DBM
        for value in (minimum - 0.01, maximum + 0.01):
            with self.subTest(value=value):
                field = NumberField(*POWER_RANGE_DBM)
                field.setText(str(value))
                self.assertIsNone(field.number())

    def test_scan_row_limits_come_from_the_shared_constants(self):
        # ScanRow 只包裹共享范围：起始/终止用功率范围，步长用步长范围。
        source = QUICK_EDITOR.read_text(encoding="utf-8")
        self.assertIn("POWER_RANGE_DBM", source)
        self.assertIn("POWER_STEP_RANGE_DB", source)
        self.assertNotIn("config_page_widgets", source)


class QuickEditorImportChainTests(unittest.TestCase):
    def test_import_chain_uses_the_shared_fields_module(self):
        closure = presentation_closure(QUICK_EDITOR, QUICK_EDITOR_MODULE)

        self.assertIn("presentation.qt.configuration_fields", closure)

    def test_import_chain_no_longer_reaches_widgets_form_modules(self):
        closure = presentation_closure(QUICK_EDITOR, QUICK_EDITOR_MODULE)

        self.assertEqual(
            closure & FORBIDDEN_IN_QUICK_EDITOR_CHAIN,
            set(),
            closure & FORBIDDEN_IN_QUICK_EDITOR_CHAIN,
        )

    def test_the_gate_would_flag_the_forbidden_forms_the_scanner_must_see(self):
        """绝对包内导入是合法写法，门禁必须解析它而不是抛异常跳过。"""
        cases = (
            ("from presentation.qt import config_page_widgets\n", "presentation.qt.config_page_widgets"),
            ("from .. import config_page_widgets\n", "presentation.qt.config_page_widgets"),
            ("from presentation.qt import config_power_section as section\n", "presentation.qt.config_power_section"),
        )
        for source, expected in cases:
            with self.subTest(source=source):
                targets = import_targets(ast.parse(source), QUICK_EDITOR_MODULE)
                self.assertIn(expected, targets)


if __name__ == "__main__":
    unittest.main()
