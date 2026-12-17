"""扫描卡面与等待牌堆共享场景：时间轴、位姿与画法只在 ``scan_card_scene`` 里实现一次。

这里直接对场景模块设门禁：Widgets 宿主与 QML 绘制项读同一份卡面与时间轴，因此

- 场景模块可以在没有 ``QWidget``、没有宿主模块的情况下导入（子进程核对）；
- 等待一轮的摊开、停顿、捻牌、叠回全部由绝对 ``elapsed`` 算出，整轮回到同一叠；
- 卡面、标题光晕与整叠牌预渲染对同一输入给出同一张图；跨模块消费者拿到的公开名与私有
  实现是同一对象，不是第二份实现。
"""

import hashlib
import math
import os
import subprocess
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF, Qt  # noqa: E402
from PySide6.QtGui import QImage, QPainter, QPixmap  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _application():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _scene():
    from presentation.qt import scan_card_scene

    return scan_card_scene


def _digest(image: QImage) -> str:
    payload = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return hashlib.sha256(bytes(payload.constBits())).hexdigest()


class ScanCardSceneImportTests(unittest.TestCase):
    """场景模块不得把 QWidget 或 Widgets 宿主拉进导入闭包。"""

    def test_scene_module_imports_without_qtwidgets(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.scan_card_scene; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]", "场景模块不得导入 QWidget")

    def test_scene_module_import_closure_stays_on_shared_pure_modules(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.scan_card_scene; "
                "allowed = {'presentation.qt', 'presentation.qt.photon_card', "
                "'presentation.qt.scan_card_scene', 'presentation.qt.theme'}; "
                "print(sorted(m for m in sys.modules "
                "if m.startswith('presentation.qt.') and m not in allowed))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]", "场景模块不得带入宿主或页面模块")


class ScanCardSceneSurfaceTests(unittest.TestCase):
    """跨模块消费者只依赖公开名；公开名与私有实现必须是同一对象。"""

    def test_public_names_are_the_private_implementation(self):
        module = _scene()
        for public, private in (
            ("CardPose", "_CardPose"),
            ("CYBER_PERIOD_MS", "_CYBER_PERIOD_MS"),
            ("SHADOW_LAYERS", "_SHADOW_LAYERS"),
            ("WAIT_SPRITE_PAD", "_WAIT_SPRITE_PAD"),
            ("paint_card_particles", "_paint_card_particles"),
            ("render_card_face", "_render_card_face"),
            ("render_title_halo", "_render_title_halo"),
            ("render_wait_sprites", "_render_wait_sprites"),
        ):
            with self.subTest(name=public):
                self.assertIs(
                    getattr(module, public),
                    getattr(module, private),
                    f"{public} 必须是 {private} 的同一对象",
                )

    def test_public_names_are_exported(self):
        module = _scene()
        for name in (
            "paint_scan_card",
            "paint_card_back",
            "wait_poses_at",
            "wait_open_amounts_at",
            "render_wait_sprites",
            "WAIT_CYCLE_MS",
            "WAIT_STACK_WIDTH",
        ):
            with self.subTest(name=name):
                self.assertIn(name, module.__all__)


class WaitTimelineTests(unittest.TestCase):
    """等待一轮：摊开 → 停一下并捻过一遍 → 叠回 → 停一下。"""

    def test_cycle_is_the_sum_of_the_two_fans_and_stops(self):
        module = _scene()
        self.assertEqual(
            module.WAIT_CYCLE_MS,
            module.WAIT_FAN_MS
            + module.WAIT_HOLD_MS
            + module.WAIT_FAN_MS
            + module.WAIT_PAUSE_MS,
        )
        self.assertEqual(
            module.WAIT_SPRITE_PAD,
            module._WAIT_SHADOW_PAD,
        )

    def test_stacked_state_has_every_card_on_the_pile(self):
        module = _scene()
        poses = module.wait_poses_at(0.0)
        self.assertEqual(len(poses), module.WAIT_STACK_CARDS)
        self.assertTrue(all(pose.is_stacked() for pose in poses))
        amounts = module.wait_open_amounts_at(0.0)
        self.assertEqual(amounts, (0.0,) * module.WAIT_STACK_CARDS)

    def test_fanned_state_opens_every_card_and_is_symmetric(self):
        module = _scene()
        amounts = module.wait_open_amounts_at(module.WAIT_FAN_MS)
        self.assertEqual(amounts, (1.0,) * module.WAIT_STACK_CARDS)
        poses = module.wait_poses_at(module.WAIT_FAN_MS)
        middle = module.WAIT_STACK_CARDS // 2
        self.assertEqual(poses[middle].angle, 0.0)
        for offset in range(1, middle + 1):
            left = poses[middle - offset]
            right = poses[middle + offset]
            self.assertAlmostEqual(left.angle, -right.angle, places=6)
            self.assertAlmostEqual(left.x, -right.x, places=6)
            self.assertAlmostEqual(left.y, right.y, places=6)

    def test_ripple_only_lifts_cards_up(self):
        module = _scene()
        poses = module.wait_poses_at(module.WAIT_FAN_MS + 120.0)
        for pose in poses:
            radians = math.radians(pose.angle)
            rested = module.WAIT_FAN_PIVOT * (1.0 - math.cos(radians))
            self.assertLessEqual(
                pose.y, rested + 1e-9, "捻牌只把卡向上抬，不改变扇形角度"
            )

    def test_elapsed_is_folded_into_one_cycle(self):
        module = _scene()
        self.assertEqual(
            module.wait_poses_at(0.0), module.wait_poses_at(float(module.WAIT_CYCLE_MS))
        )
        self.assertEqual(
            module.wait_poses_at(100.0),
            module.wait_poses_at(100.0 + module.WAIT_CYCLE_MS),
        )


class ScanCardScenePaintTests(unittest.TestCase):
    """绘制入口是纯输入 → 纯输出：同一输入给出同一张图。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def _painted(self, ambient: float, particle: float) -> QPixmap:
        module = _scene()
        face = module.render_card_face(180, 240, 1.0)
        halo = module.render_title_halo(module.CARD_TEXT, 1.0)
        pixmap = QPixmap(180, 240)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing, True)
        module.paint_scan_card(
            painter,
            QRectF(0.0, 0.0, 180.0, 240.0),
            face=face,
            halo=halo,
            ambient=ambient,
            particle=particle,
            hover=0.0,
        )
        painter.end()
        return pixmap

    def test_card_face_and_halo_are_deterministic(self):
        module = _scene()
        self.assertEqual(
            _digest(module.render_card_face(180, 240, 1.0).toImage()),
            _digest(module.render_card_face(180, 240, 1.0).toImage()),
        )
        self.assertEqual(
            _digest(module.render_title_halo(module.CARD_TEXT, 1.0).toImage()),
            _digest(module.render_title_halo(module.CARD_TEXT, 1.0).toImage()),
        )

    def test_paint_scan_card_is_deterministic_and_reads_the_phases(self):
        first = _digest(self._painted(0.0, 0.0).toImage())
        second = _digest(self._painted(0.0, 0.0).toImage())
        self.assertEqual(first, second)
        self.assertNotEqual(first, _digest(self._painted(0.5, 0.4).toImage()))

    def test_wait_sprites_cover_the_whole_deck_with_padding(self):
        module = _scene()
        sprites = module.render_wait_sprites(180, 240, 1.0)
        self.assertEqual(len(sprites), module.WAIT_STACK_CARDS)
        pad = module.WAIT_SPRITE_PAD
        self.assertEqual(sprites[0].width(), 180 + 2 * pad)
        self.assertEqual(sprites[0].height(), 240 + 2 * pad + module._WAIT_SHADOW_DROP)
        front = _digest(sprites[0].toImage())
        back = _digest(sprites[1].toImage())
        self.assertNotEqual(front, back, "最上面那张是卡面，其余是牌背")
        # 牌背逐张压暗：第 1 张与第 2 张不是同一张图，但尺寸完全一样。
        self.assertNotEqual(back, _digest(sprites[2].toImage()))
        self.assertEqual(sprites[1].size(), sprites[2].size())

    def test_card_back_is_deterministic(self):
        module = _scene()
        images = []
        for _ in range(2):
            pixmap = QPixmap(180, 240)
            pixmap.fill(Qt.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setClipRect(pixmap.rect())
            module.paint_card_back(painter, QRectF(0.0, 0.0, 180.0, 240.0))
            painter.end()
            images.append(_digest(pixmap.toImage()))
        self.assertEqual(images[0], images[1])


if __name__ == "__main__":
    unittest.main()
