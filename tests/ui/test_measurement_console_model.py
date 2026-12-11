"""运行控制台检查模型：隔离的纯函数入口与时间文案。"""

import unittest

from presentation.qt.measurement_console_model import (
    CheckState,
    ConsoleCheck,
    archive_check,
    input_check,
    run_session_check,
    run_started_text,
    wiring_check,
)


class ConsoleCheckTests(unittest.TestCase):
    def test_check_carries_label_state_and_detail(self):
        check = ConsoleCheck("执行会话", CheckState.READY, "已连接运行")

        self.assertEqual(check.label, "执行会话")
        self.assertIs(check.state, CheckState.READY)
        self.assertEqual(check.detail, "已连接运行")

    def test_check_rejects_invalid_fields(self):
        with self.assertRaises(ValueError):
            ConsoleCheck("  ", CheckState.READY)
        with self.assertRaises(TypeError):
            ConsoleCheck("执行会话", "ready")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ConsoleCheck("执行会话", CheckState.READY, None)  # type: ignore[arg-type]


class ConsoleCheckHelperTests(unittest.TestCase):
    def test_run_session_check_reads_only_a_run_id(self):
        self.assertIs(run_session_check("run-1").state, CheckState.READY)
        self.assertIs(run_session_check(None).state, CheckState.WAITING)
        self.assertIs(run_session_check("  ").state, CheckState.WAITING)
        self.assertEqual(run_session_check(None).label, "执行会话")

    def test_run_started_text_only_decodes_generated_run_ids(self):
        text = run_started_text("20261114T201158Z_922f77f9")

        self.assertRegex(text, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertNotIn("20261114T201158Z", text)
        self.assertIsNone(run_started_text("run-1"))
        self.assertIsNone(run_started_text("20261112T101010"))
        self.assertIsNone(run_started_text(None))
        self.assertIsNone(run_started_text(123))  # type: ignore[arg-type]

    def test_input_check_marks_the_missing_calibration_input(self):
        self.assertIs(input_check("线损结果", True).state, CheckState.READY)
        self.assertEqual(input_check("线损结果", False).detail, "待选择")
        self.assertIs(input_check("线损结果", False).state, CheckState.WAITING)
        with self.assertRaises(TypeError):
            input_check("线损结果", "yes")  # type: ignore[arg-type]

    def test_wiring_is_optional_because_it_is_confirmed_at_start(self):
        check = wiring_check()

        self.assertIs(check.state, CheckState.OPTIONAL)
        self.assertEqual(check.detail, "开始时确认")

    def test_archive_check_distinguishes_unconfigured_missing_and_ready(self):
        self.assertEqual(
            archive_check(None, configured=False).detail, "未配置归档位置"
        )
        self.assertIs(
            archive_check(None, configured=False).state, CheckState.WAITING
        )
        self.assertEqual(archive_check(None, configured=True).detail, "等待运行")
        self.assertIs(
            archive_check("runs/run-1", configured=True).state, CheckState.READY
        )
        with self.assertRaises(TypeError):
            archive_check("runs/run-1", configured=1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
