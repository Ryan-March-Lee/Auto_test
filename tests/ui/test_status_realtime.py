"""Shared realtime buffer and QML status-line/badge behavior."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from presentation.qt.realtime_buffer import RealtimeMeasurementBuffer
from presentation.qt.quick.status_line_adapter import StatusAdapter
from presentation.qt.quick.workspace_status_adapter import BadgeAdapter
from presentation.qt.theme import TOKENS
from tests.support.qml_test_host import QmlTestHost
from tests.support.qt_cleanup import destroy_widgets


class RealtimeBufferTests(unittest.TestCase):
    def test_arrival_tracking_keeps_frequency_list_sorted_during_manual_browsing(self):
        buffer = RealtimeMeasurementBuffer(follow_arrivals=True)
        buffer.store({"frequency": 5.8})
        buffer.store({"frequency": 2.4})
        self.assertEqual(buffer.frequencies, [2.4, 5.8])
        self.assertEqual(buffer.current()["frequency"], 2.4)
        self.assertTrue(buffer.select(1))
        self.assertTrue(buffer.user_browsing)
        buffer.store({"frequency": 3.5})
        self.assertEqual(buffer.current()["frequency"], 5.8)
        buffer.follow_latest()
        self.assertEqual(buffer.current()["frequency"], 3.5)

    def test_sorts_frequencies_and_follows_latest_until_user_browses(self):
        buffer = RealtimeMeasurementBuffer()
        buffer.store({"frequency": "5.8", "value": 1})
        buffer.store({"frequency": "2.4", "value": 2})
        self.assertEqual(buffer.frequencies, [2.4, 5.8])
        self.assertEqual(buffer.current()["value"], 1)
        buffer.previous()
        self.assertTrue(buffer.user_browsing)
        buffer.store({"frequency": "6.0", "value": 3})
        self.assertEqual(buffer.current()["value"], 2)
        buffer.next()
        buffer.next()
        self.assertFalse(buffer.user_browsing)
        buffer.store({"frequency": "6.2", "value": 4})
        self.assertEqual(buffer.current()["value"], 4)

    def test_invalid_and_clear(self):
        buffer = RealtimeMeasurementBuffer()
        self.assertFalse(buffer.store({"frequency": "bad"}))
        self.assertFalse(buffer.store({"frequency": float("nan")}))
        buffer.store({"frequency": "2.40", "value": 1})
        buffer.store({"frequency": 2.4, "value": 2})
        self.assertEqual(buffer.frequencies, [2.4])
        self.assertEqual(buffer.current()["value"], 2)
        frequencies = buffer.frequencies
        frequencies.append(9.9)
        data = buffer.data
        data["2.4"]["value"] = 99
        self.assertEqual(buffer.frequencies, [2.4])
        self.assertEqual(buffer.current()["value"], 2)
        buffer.store({"frequency": 1.0})
        buffer.clear()
        self.assertEqual(buffer.data, {})
        self.assertEqual(buffer.frequencies, [])
        self.assertFalse(buffer.user_browsing)

    def test_select_latest_frequency_resumes_following(self):
        buffer = RealtimeMeasurementBuffer()
        for frequency in (1.0, 2.0, 3.0):
            buffer.store({"frequency": frequency, "value": frequency})

        self.assertTrue(buffer.select(0))
        self.assertEqual(buffer.current()["value"], 1.0)
        self.assertTrue(buffer.user_browsing)

        self.assertTrue(buffer.select(2))
        self.assertEqual(buffer.current()["value"], 3.0)
        self.assertFalse(buffer.user_browsing)

        buffer.store({"frequency": 4.0, "value": 4.0})
        self.assertEqual(buffer.current()["value"], 4.0)

    def test_next_at_the_last_frequency_resumes_following(self):
        buffer = RealtimeMeasurementBuffer()
        for frequency in (1.0, 2.0):
            buffer.store({"frequency": frequency, "value": frequency})
        buffer.select(1)

        buffer.next()

        self.assertFalse(buffer.user_browsing, "最后一个频点上再点下一个恢复自动跟随")
        buffer.store({"frequency": 3.0, "value": 3.0})
        self.assertEqual(buffer.current()["value"], 3.0)

    def test_select_and_index_of_reject_invalid_values(self):
        buffer = RealtimeMeasurementBuffer()
        buffer.store({"frequency": 2.4})

        self.assertEqual(buffer.index_of(2.4), 0)
        self.assertEqual(buffer.index_of("2.40"), 0)
        self.assertIsNone(buffer.index_of("bad"))
        self.assertIsNone(buffer.index_of(float("inf")))
        self.assertIsNone(buffer.index_of(9.9))
        self.assertFalse(buffer.select(1))
        with self.assertRaises(TypeError):
            buffer.select(True)
        with self.assertRaises(TypeError):
            buffer.select("0")


class StatusAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _adapter(self):
        self._parent = QObject()
        return StatusAdapter(self._parent)

    def test_one_line_status_shows_only_the_latest_message(self):
        adapter = self._adapter()
        adapter.add_log_message("", initial=True)
        self.assertEqual(adapter.text, "暂无状态")
        self.assertEqual(adapter.messages_list, [])

        adapter.add_log_message("first")
        self.assertEqual(adapter.text, "first")
        self.assertIn("first", adapter.history)
        adapter.add_log_message("second")
        self.assertEqual(adapter.text, "second")
        self.assertEqual(adapter.messages_list, ["first", "second"])
        self.assertIn("first", adapter.history)
        self.assertIn("second", adapter.history)

    def test_multiline_message_is_compressed_on_the_line_and_kept_in_tooltip(self):
        adapter = self._adapter()
        adapter.add_log_message("<b>错误</b> & 路径\n第二行")

        self.assertEqual(adapter.text, "<b>错误</b> & 路径 第二行")
        self.assertTrue(adapter.history.startswith("<qt>"))
        self.assertIn("&lt;b&gt;", adapter.history)
        self.assertIn("&amp;", adapter.history)
        self.assertIn("<br>", adapter.history)

    def test_blank_message_still_counts_without_showing_an_empty_line(self):
        adapter = self._adapter()
        adapter.add_log_message("   ")

        self.assertEqual(adapter.text, "—")
        self.assertEqual(adapter.messages_list, ["   "])

    def test_clear_log_resets_the_line_and_history(self):
        adapter = self._adapter()
        adapter.add_log_message("first")

        adapter.clear_log()

        self.assertEqual(adapter.text, "暂无状态")
        self.assertEqual(adapter.messages_list, [])
        self.assertEqual(adapter.history, "")

    def test_status_line_qml_keeps_text_selectable_and_theme_bound(self):
        from presentation.qt.quick.theme import quick_theme

        self._parent = QObject()
        adapter = StatusAdapter(self._parent)
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        host.resize(500, 40)
        host.load_component(
            "StatusLine.qml", {"adapter": adapter, "theme": quick_theme()}
        )
        host.show()
        self.app.processEvents()
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        status = host.rootObject().findChild(QObject, "statusLine")

        self.assertIsNotNone(status)
        self.assertTrue(status.property("selectByMouse"))
        self.assertEqual(status.property("color").name().lower(), TOKENS["text"].lower())
        caption = host.rootObject().findChild(QObject, "statusCaption")
        self.assertEqual(caption.property("color").name().lower(), TOKENS["text_secondary"].lower())

    def test_workspace_mode_badge_uses_existing_theme_roles(self):
        self._parent = QObject()
        adapter = BadgeAdapter(self._parent, "仿真运行")
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        host.resize(220, 36)
        host.load_component("WorkspaceStatus.qml", {"adapter": adapter})
        host.show()
        self.app.processEvents()
        item = host.rootObject().findChild(QObject, "workspaceModeBadge")
        background = host.rootObject().findChild(QObject, "workspaceModeBadgeBackground")

        self.assertIsNotNone(item)
        self.assertIsNotNone(background)
        self.assertEqual(item.property("color").name().lower(), TOKENS["primary_pressed"].lower())
        self.assertEqual(TOKENS["primary_soft_border"], adapter.property("borderColor"))
        self.assertEqual(background.property("color").name().lower(), TOKENS["primary_soft"].lower())
        self.assertEqual(background.property("radius"), 11)


if __name__ == "__main__":
    unittest.main()
