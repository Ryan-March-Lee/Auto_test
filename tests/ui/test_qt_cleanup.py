import os
import unittest

from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid

from tests.support.qt_cleanup import destroy_widgets


class QtCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_delete_is_delivered_before_cleanup_returns(self):
        widget = QWidget()
        destroy_widgets(widget)
        self.assertFalse(isValid(widget))

    def test_refused_close_does_not_delete_widget(self):
        class RefusingWidget(QWidget):
            refuse = True

            def closeEvent(self, event):
                if self.refuse:
                    event.ignore()
                else:
                    event.accept()

        widget = RefusingWidget()
        try:
            with self.assertRaises(AssertionError):
                destroy_widgets(widget)
            self.assertTrue(isValid(widget))
        finally:
            widget.refuse = False
            destroy_widgets(widget)
