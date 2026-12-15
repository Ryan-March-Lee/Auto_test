"""步骤 12 收尾：连接说明对话框的失败语义。

连接图不可用（可选依赖缺失、图工厂失败、未知图类型）时对话框必须给出原因，
并且**禁用确认按钮**：看不到接线图就不能完成现场接线确认。图构建与尺寸计算由
`connection_diagram_model` 提供，本文件只覆盖 QDialog 宿主。
"""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from presentation.qt.connection_diagram_model import dialog_size
from presentation.qt.connection_dialog import ConnectionDialog
from tests.support.qt_cleanup import destroy_widgets


def _application():
    return QApplication.instance() or QApplication([])


class ConnectionDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = _application()

    def test_confirm_is_available_only_when_the_diagram_rendered(self):
        dialog = ConnectionDialog("amplifier_test")
        self.addCleanup(dialog.deleteLater)

        self.assertIsNone(dialog.unavailable_reason)
        self.assertTrue(dialog.ok_btn.isEnabled())
        self.assertTrue(dialog.cancel_btn.isEnabled())

    def test_confirm_is_disabled_when_the_diagram_is_unavailable(self):
        dialog = ConnectionDialog("不存在的图")
        self.addCleanup(dialog.deleteLater)

        self.assertIsNotNone(dialog.unavailable_reason)
        self.assertFalse(dialog.ok_btn.isEnabled())
        self.assertTrue(dialog.cancel_btn.isEnabled())

    def test_render_failure_also_disables_the_confirmation(self):
        from presentation.qt import connection_diagrams

        with patch.object(
            connection_diagrams.ConnectionDiagram,
            "create_amplifier_test",
            side_effect=ValueError("图数据非法"),
        ):
            dialog = ConnectionDialog("amplifier_test")
        self.addCleanup(dialog.deleteLater)

        self.assertFalse(dialog.ok_btn.isEnabled())
        self.assertIn("图数据非法", dialog.unavailable_reason)

    def test_combined_diagram_is_a_view_only_window(self):
        for diagram_type in ("cable_loss_paths", "cable_loss_paths_no_driver"):
            with self.subTest(diagram_type=diagram_type):
                dialog = ConnectionDialog(diagram_type)
                self.addCleanup(dialog.deleteLater)

                self.assertTrue(dialog.view_only)
                self.assertEqual(dialog.windowTitle(), "线损测量连接图")
                self.assertEqual(dialog.close_btn.text(), "关闭")
                self.assertFalse(hasattr(dialog, "ok_btn"))
                self.assertFalse(hasattr(dialog, "cancel_btn"))

    def test_driver_mapping_view_is_read_only_with_its_own_title(self):
        dialog = ConnectionDialog("driver_mapping_view")
        self.addCleanup(dialog.deleteLater)

        self.assertTrue(dialog.view_only)
        self.assertEqual(dialog.windowTitle(), "驱动映射连接图")
        self.assertEqual(dialog.close_btn.text(), "关闭")
        self.assertEqual(dialog.close_btn.property("variant"), "primary")
        self.assertFalse(hasattr(dialog, "ok_btn"))
        self.assertFalse(hasattr(dialog, "cancel_btn"))

    def test_dialog_uses_the_shared_size_for_its_figure(self):
        dialog = ConnectionDialog("amplifier_test")
        self.addCleanup(destroy_widgets, dialog)

        self.assertEqual((dialog.width(), dialog.height()), dialog_size(dialog.figure))


if __name__ == "__main__":
    unittest.main()
