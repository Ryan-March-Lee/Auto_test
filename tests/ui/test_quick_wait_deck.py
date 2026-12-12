"""核对等待牌堆的两端姿态来自同一条纯函数（Widgets 控件与 QML 主题常量）。"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from presentation.qt import scan_card_scene
from presentation.qt.quick.theme import quick_theme


class WaitDeckTimelineTests(unittest.TestCase):
    """``scan_card_scene.wait_poses_at`` 是两端共用的唯一时间轴。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_theme_cycle_matches_the_shared_timeline(self):
        theme = quick_theme()
        self.assertEqual(theme["motionWaitCycleMs"], scan_card_scene.WAIT_CYCLE_MS)
        self.assertEqual(theme["waitStackCards"], scan_card_scene.WAIT_STACK_CARDS)

    def test_stacked_state_has_every_card_on_the_pile(self):
        poses = scan_card_scene.wait_poses_at(0.0)
        self.assertEqual(len(poses), scan_card_scene.WAIT_STACK_CARDS)
        for pose in poses:
            self.assertTrue(pose.is_stacked(), pose)

    def test_fanned_state_is_symmetric_around_the_centre_card(self):
        # 摊满那一刻（``WAIT_FAN_MS``）捻牌波纹还没起步，整把牌严格左右对称。
        poses = scan_card_scene.wait_poses_at(scan_card_scene.WAIT_FAN_MS)
        middle = scan_card_scene.WAIT_STACK_CARDS // 2
        self.assertEqual(poses[middle].angle, 0.0)
        for offset in range(1, middle + 1):
            left = poses[middle - offset]
            right = poses[middle + offset]
            self.assertAlmostEqual(left.angle, -right.angle, places=6)
            self.assertAlmostEqual(left.x, -right.x, places=6)
            self.assertAlmostEqual(left.y, right.y, places=6)

    def test_widgets_stack_reads_the_same_function(self):
        from presentation.qt.scan_card import ScanWaitStack

        stack = ScanWaitStack()
        self.addCleanup(stack.deleteLater)
        for elapsed in (0.0, 260.0, 640.0, 1300.0, 2100.0):
            with self.subTest(elapsed=elapsed):
                self.assertEqual(
                    stack.poses_at(elapsed), scan_card_scene.wait_poses_at(elapsed)
                )
                self.assertEqual(
                    stack.open_amounts_at(elapsed),
                    scan_card_scene.wait_open_amounts_at(elapsed),
                )


if __name__ == "__main__":
    unittest.main()
