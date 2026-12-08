import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtQuick import QQuickWindow
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid

from tests.support.qt_cleanup import (
    QmlWindowDestruction,
    destroy_qml_window,
    destroy_widgets,
    flush_deferred_deletes,
)


class _DestroyEngine:
    def __init__(self, window, *, leak_window=None):
        self.window = window
        self.leak_window = leak_window
        self.destroy_calls = 0

    def destroy(self):
        self.destroy_calls += 1
        if self.leak_window is not None and self.destroy_calls == 1:
            self.leaked_window = self.leak_window()
            self.leaked_window.setObjectName("leakedQmlWindow")
            self.leaked_window.show()
        if isValid(self.window):
            self.window.deleteLater()


class QtCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if not isinstance(cls.app, QApplication):
            raise RuntimeError("UI tests require an existing QApplication")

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


class QmlWindowCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if not isinstance(cls.app, QApplication):
            raise RuntimeError("UI tests require an existing QApplication")

    def test_destroy_records_cpp_and_wrapper_release(self):
        window = QQuickWindow()
        engine = _DestroyEngine(window)
        destruction = destroy_qml_window(window, engine, close=False)
        self.assertEqual(engine.destroy_calls, 2)
        self.assertIsInstance(destruction, QmlWindowDestruction)
        del window, engine
        destruction.assert_released()
        self.assertIn("root_cpp_destroyed=True", destruction.report())

    def test_destroy_rejects_a_new_top_level_window_leak(self):
        window = QQuickWindow()
        engine = _DestroyEngine(window, leak_window=QQuickWindow)
        leaked = []
        original_destroy = engine.destroy

        def destroy_and_capture():
            original_destroy()
            leaked.extend(
                candidate for candidate in self.app.topLevelWindows()
                if candidate.objectName() == "leakedQmlWindow"
            )

        engine.destroy = destroy_and_capture
        self.addCleanup(self._destroy_engine_windows, engine, leaked)
        with self.assertRaisesRegex(AssertionError, "残留额外顶层窗口"):
            destroy_qml_window(window, engine, close=False)
        self.assertGreaterEqual(len(leaked), 1)

    @staticmethod
    def _destroy_engine_windows(engine, leaked):
        engine_window = getattr(engine, "leaked_window", None)
        for window in (engine_window, *leaked):
            if window is not None and isValid(window):
                window.deleteLater()
        flush_deferred_deletes()


if __name__ == "__main__":
    unittest.main()
