"""仪器卡片共享模型：图片解析/缓存、设备码、行几何与 GUI 线程边界。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QRect, QRectF, QThread  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter  # noqa: E402

from presentation.qt.instrument_card_model import (
    CARD_ADDRESS_HEIGHT,
    CARD_BORDER_WIDTH,
    CARD_CONTENT_MARGINS,
    CARD_CONTENT_SPACING,
    CARD_HEIGHT,
    CARD_MIN_WIDTH,
    CARD_PICTURE_HEIGHT,
    CARD_PICTURE_MARGIN,
    CARD_WIDTH,
    CardRowPlan,
    InstrumentCardData,
    _content_rect,
    _desaturated_pixmap,
    card_address_rect,
    card_border_width,
    card_caption_height,
    card_code_rect,
    card_inner_rect,
    card_picture_rect,
    card_row_plan,
    card_size,
    card_status_height,
    device_code,
    instrument_picture,
    instrument_picture_path,
    picture_target_rect,
)


def photo(width: int, height: int, subject: QRect, *, transparent: bool = True) -> QImage:
    image = QImage(width, height, QImage.Format_RGBA8888)
    image.fill(QColor(0, 0, 0, 0) if transparent else QColor(254, 254, 254))
    painter = QPainter(image)
    painter.fillRect(subject, QColor(40, 160, 80))
    painter.end()
    return image


class InstrumentCardModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # QFontMetrics used by row planning requires a live QApplication.
        from presentation.qt.main_window import build_application

        cls.application = build_application([])

    def test_data_is_frozen_and_caption_has_one_implementation(self):
        data = InstrumentCardData("h", model="DP832A", role="电源")
        with self.assertRaises(FrozenInstanceError):
            data.code = "OTHER"  # type: ignore[misc]
        self.assertEqual(data.caption(), "DP832A·电源")
        self.assertEqual(InstrumentCardData("h", model="DP832A").caption(), "DP832A")
        self.assertEqual(InstrumentCardData("h", role="电源").caption(), "电源")
        self.assertEqual(InstrumentCardData("h").caption(), "")

    def test_device_code_prefers_registered_label_then_full_code_then_model(self):
        identity = SimpleNamespace(model="DP832A", full_code="DP8B214901519")
        for label, expected in (("DP8B1519", "DP8B1519"), ("", "DP8B214901519")):
            with self.subTest(label=label):
                device = SimpleNamespace(identity=identity, label=label, visa_address="TCPIP0::192.168.1.102::INSTR")
                self.assertEqual(device_code(device), (expected, "地址 TCPIP0::192.168.1.102::INSTR"))

    def test_device_code_uses_last_ip_port_and_unknown_visitor(self):
        device = SimpleNamespace(identity=SimpleNamespace(model="", full_code=""), label="", ip="192.168.1.102", port="5000")
        self.assertEqual(device_code(device), ("", "探测端口 5000\n地址 TCPIP0::192.168.1.102::inst0::INSTR"))
        self.assertEqual(device_code(object(), 0), ("未识别 #1", ""))

    def test_picture_lookup_prefers_role_then_model_keyword(self):
        self.assertIsNotNone(instrument_picture_path("power_supply", "unknown"))
        self.assertIsNotNone(instrument_picture_path(model="SMW200A"))
        self.assertIsNone(instrument_picture_path("unknown", "unknown"))

    def test_subject_rect_excludes_transparent_and_flat_background(self):
        for transparent in (True, False):
            with self.subTest(transparent=transparent):
                rect = _content_rect(photo(600, 300, QRect(150, 60, 300, 180), transparent=transparent))
                quantum = 2.0 * 600 / 128
                for value, expected in zip((rect.x(), rect.y(), rect.width(), rect.height()), (150.0, 60.0, 300.0, 180.0)):
                    self.assertAlmostEqual(value, expected, delta=quantum)

    def test_subject_rect_falls_back_to_full_image(self):
        self.assertEqual(_content_rect(photo(300, 200, QRect(0, 0, 300, 200))), QRectF(0, 0, 300, 200))
        self.assertEqual(_content_rect(QImage()), QRectF())

    def test_picture_target_is_centered_and_preserves_aspect(self):
        target = picture_target_rect(QRectF(0, 0, 200, 100), QRectF(0, 0, 100, 100))
        self.assertEqual(target, QRectF(4, 27, 92, 46))
        self.assertTrue(picture_target_rect(QRectF(), QRectF(0, 0, 100, 100)).isEmpty())

    def test_size_contract_rejects_non_positive_and_non_integer(self):
        self.assertEqual(card_size(), (CARD_WIDTH, CARD_HEIGHT))
        for value, error in ((True, TypeError), (190.0, TypeError), (0, ValueError), (-1, ValueError)):
            with self.subTest(value=value), self.assertRaises(error):
                card_size(value)

    def test_row_geometry_matches_fixed_baseline(self):
        data = InstrumentCardData("h", code="DP8B1519", model="DP832A", role="电源", address="192.168.1.102", status="已按配置预选")
        plan = card_row_plan(data)
        self.assertIsInstance(plan, CardRowPlan)
        self.assertEqual(plan.inner, QRectF(11, 13, 168, 228))
        self.assertEqual(plan.code, QRectF(11, 13, 168, 56))
        self.assertEqual(plan.picture, QRectF(11, 77, 168, 91))
        self.assertEqual(plan.status, QRectF(11, 176, 168, card_status_height(data.status, 168)))
        self.assertEqual(plan.caption, QRectF(11, 203, 168, card_caption_height()))
        self.assertEqual(plan.address, QRectF(11, 225, 168, CARD_ADDRESS_HEIGHT))
        self.assertEqual(len(plan.rows()), 5)

    def test_narrow_rows_never_overlap_or_leave_content_area(self):
        for width in (CARD_WIDTH, CARD_MIN_WIDTH, 175, 120):
            for status in ("", "已按配置预选", "未登记设备，无法确定测试角色，请先登记设备再扫描一次以完成身份匹配"):
                with self.subTest(width=width, status=status):
                    plan = card_row_plan(InstrumentCardData("h", code="CODE", address="192.168.1.102", status=status), width=width)
                    rows = plan.rows()
                    for row in rows:
                        self.assertGreaterEqual(row.left(), plan.inner.left())
                        self.assertLessEqual(row.right(), plan.inner.right())
                        self.assertGreaterEqual(row.top(), plan.inner.top())
                        self.assertLessEqual(row.bottom(), plan.inner.bottom())
                    for previous, following in zip(rows, rows[1:]):
                        self.assertLessEqual(previous.bottom(), following.top())

    def test_single_row_queries_agree_with_plan(self):
        plan = card_row_plan(InstrumentCardData("h", address="192.168.1.102"))
        self.assertEqual(card_inner_rect(), plan.inner)
        self.assertEqual(card_code_rect(), plan.code)
        self.assertEqual(card_picture_rect(), plan.picture)
        self.assertEqual(card_address_rect(), plan.address)
        self.assertEqual(card_border_width(InstrumentCardData("h")), CARD_BORDER_WIDTH)
        self.assertEqual(CARD_PICTURE_HEIGHT, 104)
        self.assertEqual(CARD_PICTURE_MARGIN, 4)
        self.assertEqual(CARD_CONTENT_MARGINS, (10, 12, 10, 10))
        self.assertEqual(CARD_CONTENT_SPACING, 8)

    def test_status_height_is_zero_for_empty_and_one_line_floor_for_zero_width(self):
        self.assertEqual(card_status_height("", 168), 0)
        self.assertEqual(card_status_height("状态", 0), card_status_height("状态", 168))


class InstrumentPictureGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from presentation.qt.main_window import build_application

        cls.application = build_application([])

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)

    def save(self, image: QImage) -> Path:
        path = Path(self._directory.name) / "instrument.png"
        self.assertTrue(image.save(str(path)))
        return path

    def test_cache_returns_same_picture_and_decodes_on_gui_thread(self):
        path = self.save(photo(400, 200, QRect(100, 20, 200, 160)))
        picture = instrument_picture(path)
        self.assertIs(picture, instrument_picture(path))
        self.assertFalse(picture.is_empty())
        quantum = 2.0 * 400 / 128
        for value, expected in zip((picture.content.x(), picture.content.y(), picture.content.width(), picture.content.height()), (100.0, 20.0, 200.0, 160.0)):
            self.assertAlmostEqual(value, expected, delta=quantum)
        self.assertIs(QThread.currentThread(), QCoreApplication.instance().thread())

    def test_missing_path_returns_empty_picture(self):
        self.assertTrue(instrument_picture(None).is_empty())
        self.assertTrue(instrument_picture(Path(self._directory.name) / "missing.png").is_empty())

    def test_desaturation_preserves_alpha_and_device_pixel_ratio(self):
        from PySide6.QtGui import QPixmap

        image = photo(2, 1, QRect(0, 0, 2, 1))
        image.setPixelColor(0, 0, QColor(200, 40, 80, 128))
        original = QPixmap.fromImage(image)
        original.setDevicePixelRatio(2.0)
        muted = _desaturated_pixmap(original)
        self.assertEqual(muted.devicePixelRatio(), 2.0)
        self.assertEqual(muted.toImage().pixelColor(0, 0).alpha(), 128)
        self.assertEqual(muted.toImage().pixelColor(0, 0).red(), muted.toImage().pixelColor(0, 0).green())
        self.assertEqual(muted.toImage().pixelColor(0, 0).green(), muted.toImage().pixelColor(0, 0).blue())

    def test_display_pixmap_uses_muted_only_when_requested_and_available(self):
        path = self.save(photo(400, 200, QRect(100, 20, 200, 160)))
        picture = instrument_picture(path)
        self.assertIs(picture.display_pixmap(), picture.pixmap)
        self.assertIs(picture.display_pixmap(True), picture.muted_pixmap)


class InstrumentModelImportTests(unittest.TestCase):
    def test_model_import_does_not_load_qt_widgets(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [sys.executable, "-c", "import sys; import presentation.qt.instrument_card_model; print('PySide6.QtWidgets' in sys.modules)"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False")

    def test_quick_has_no_device_cards_model_import(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["git", "grep", "-nE", r"from .*device_cards import|import .*device_cards", "--", "presentation/qt/quick"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
