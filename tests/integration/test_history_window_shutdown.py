"""Window-level retry when a history session cannot finish shutdown."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from infrastructure.filesystem.paths import PathService
from presentation.qt.quick.configuration_window import build_configuration_window
from tests.support.qt_cleanup import destroy_qml_window, flush_deferred_deletes
from tests.support.quick_stage_rail import wait_for_quick


class HistoryWindowShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_failed_history_shutdown_keeps_window_open_and_public_close_can_retry(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        engine, window, wizard = build_configuration_window(
            paths=PathService(Path(temporary.name)), scanner_factory=lambda: None,
        )

        def cleanup():
            wizard.workspace.release_sessions()
            if not engine.is_destroyed:
                destroy_qml_window(window, engine)
            else:
                flush_deferred_deletes()

        self.addCleanup(cleanup)
        window.show()
        self.app.processEvents()
        permitted = QSignalSpy(wizard.close_binding.closePermitted)
        history = wizard.workspace.history

        # The runner's real timeout/retry is covered in UI tests; this injects the
        # session's False result to verify the complete public QML close bridge.
        with patch.object(history, "close", side_effect=[False, True]) as close:
            wizard.close_binding.requestClose()
            self.assertTrue(window.isVisible())
            self.assertEqual(permitted.count(), 0)

            wizard.close_binding.requestClose()
            self.assertTrue(wait_for_quick(lambda: not window.isVisible()))
            self.assertEqual(permitted.count(), 1)
            self.assertEqual(close.call_count, 2)


if __name__ == "__main__":
    unittest.main()
