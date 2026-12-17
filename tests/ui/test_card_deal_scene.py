"""发牌、翻牌与收牌共享场景：时间轴、位姿与画法只在 ``card_deal_scene`` 里实现一次。

这里直接对场景模块设门禁：QML 发牌层读取同一份 ``DealScene``，因此

- 场景模块可以在没有 ``QWidget``、没有宿主模块的情况下导入（子进程核对）；
- 时长、阶段、发牌/翻牌/收牌进度全部由绝对 ``elapsed`` 算出，不逐帧累计；
- 画法只看冻结输入：牌堆层数、裁剪、已翻开的牌与空输入都按同一份规则处理。
"""

import os
import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _application():
    from presentation.qt.main_window import build_application

    # 走正式启动路径：主题与运行时同一份。
    return build_application([])


def _scene_module():
    from presentation.qt import card_deal_scene

    return card_deal_scene


def _asset(*, front=None, back=None, back_particles: bool = False):
    """一张纯色资产：只为验证“这一帧画的是哪一面”，不依赖卡片内容。"""
    from presentation.qt.card_assets import CardAsset

    front_pixmap = QPixmap(60, 100)
    front_pixmap.fill(front or QColor(210, 220, 230))
    back_pixmap = QPixmap(60, 100)
    back_pixmap.fill(back or QColor(20, 24, 30))
    return CardAsset(
        front=front_pixmap,
        back=back_pixmap,
        width=60,
        height=100,
        radius=8.0,
        shadow_margin=12,
        back_particles=back_particles,
    )


class CardDealSceneImportTests(unittest.TestCase):
    """场景模块不得把 QWidget 或 Widgets 宿主拉进导入闭包。"""

    def test_scene_module_imports_without_qtwidgets(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.card_deal_scene; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]", "场景模块不得导入 QWidget")

    def test_scene_module_does_not_import_a_widgets_host(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.card_deal_scene; "
                "print(any(name in sys.modules for name in ("
                "'presentation.qt.quick.card_paint_types', "
                "'presentation.qt.quick.host', "
                "'presentation.qt.rack_overview_host')))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False", "场景模块不得反向导入宿主")


class CardDealSceneTimelineTests(unittest.TestCase):
    """时间轴：发牌三段、收牌两段，全部由绝对 elapsed 计算。"""

    def _items(self, count: int):
        module = _scene_module()
        return [
            module.CardDealItem(
                asset=_asset(),
                target_rect=QRectF(30.0 + index * 90.0, 40.0, 60.0, 100.0),
                index=index,
            )
            for index in range(count)
        ]

    def test_deal_timeline_matches_declared_constants(self):
        module = _scene_module()
        count = 3
        deal_end = (count - 1) * module.DEAL_STAGGER_MS + module.DEAL_FLY_MS
        duration = (
            deal_end
            + module.DEAL_SETTLE_MS
            + (count - 1) * module.FLIP_STAGGER_MS
            + module.FLIP_MS
        )
        scene = module.DealScene(self._items(count), deck=QPointF(200.0, 340.0))

        self.assertAlmostEqual(scene.duration_ms(), float(duration))
        self.assertEqual(scene.phase_at(0.0), module.DEAL_PHASE_DEALING)
        self.assertEqual(
            scene.phase_at(deal_end + module.DEAL_SETTLE_MS / 2.0),
            module.DEAL_PHASE_SETTLING,
        )
        self.assertEqual(
            scene.phase_at(deal_end + module.DEAL_SETTLE_MS + 1.0),
            module.DEAL_PHASE_FLIPPING,
        )
        self.assertEqual(scene.phase_at(scene.duration_ms()), module.DEAL_PHASE_FINISHED)

    def test_return_timeline_flips_back_then_flies(self):
        module = _scene_module()
        count = 3
        flip_end = (count - 1) * module.RETURN_FLIP_STAGGER_MS + module.RETURN_FLIP_MS
        duration = (
            flip_end
            + (count - 1) * module.RETURN_FLY_STAGGER_MS
            + module.RETURN_FLY_MS
        )
        scene = module.DealScene(
            self._items(count),
            deck=QPointF(200.0, 340.0),
            direction=module.DIRECTION_RETURN,
        )

        self.assertAlmostEqual(scene.duration_ms(), float(duration))
        self.assertEqual(scene.phase_at(0.0), module.DEAL_PHASE_FLIPPING_BACK)
        self.assertEqual(scene.phase_at(flip_end), module.DEAL_PHASE_RETURNING)
        self.assertEqual(scene.phase_at(duration), module.DEAL_PHASE_FINISHED)
        self.assertAlmostEqual(scene._return_flip_end_ms(), float(flip_end))

    def test_deal_and_flip_progress_are_absolute(self):
        module = _scene_module()
        count = 3
        deal_end = (count - 1) * module.DEAL_STAGGER_MS + module.DEAL_FLY_MS
        flip_start = deal_end + module.DEAL_SETTLE_MS
        scene = module.DealScene(self._items(count), deck=QPointF(0.0, 0.0))

        self.assertAlmostEqual(
            scene.deal_progress(1, module.DEAL_STAGGER_MS + module.DEAL_FLY_MS / 2.0),
            0.5,
        )
        self.assertAlmostEqual(scene.deal_progress(1, module.DEAL_STAGGER_MS), 0.0)
        self.assertAlmostEqual(scene.deal_progress(1, deal_end), 1.0)
        self.assertAlmostEqual(
            scene.flip_progress(
                2, flip_start + 2 * module.FLIP_STAGGER_MS + 0.5 * module.FLIP_MS
            ),
            0.5,
        )
        self.assertAlmostEqual(scene.deal_progress(-1, 400.0), 0.0)
        self.assertAlmostEqual(scene.flip_progress(count, 400.0), 0.0)

    def test_return_progress_runs_from_the_last_card_back(self):
        module = _scene_module()
        count = 3
        scene = module.DealScene(
            self._items(count),
            deck=QPointF(0.0, 0.0),
            direction=module.DIRECTION_RETURN,
        )
        flip_end = scene._return_flip_end_ms()

        # 最后一张（index 2）先翻回背面：它的 slot 是 0。
        self.assertAlmostEqual(
            scene.return_flip_progress(2, module.RETURN_FLIP_MS / 2.0), 0.5
        )
        self.assertAlmostEqual(scene.return_flip_progress(0, 0.0), 0.0)
        # 飞回阶段从翻面全部结束才开始：牌按同一顺序依次落回。
        self.assertAlmostEqual(scene.return_fly_progress(2, flip_end), 0.0)
        self.assertAlmostEqual(
            scene.return_fly_progress(2, flip_end + module.RETURN_FLY_MS / 2.0), 0.5
        )
        self.assertAlmostEqual(scene.return_fly_progress(2, scene.duration_ms()), 1.0)

    def test_progress_does_not_accumulate_between_frames(self):
        """同一个场景对象先读早帧再读晚帧，与直接用晚帧建场景结果一致。"""
        module = _scene_module()
        late = 700.0
        stepped = module.DealScene(self._items(3), deck=QPointF(0.0, 0.0))
        value = 0.0
        for elapsed in (0.0, 120.0, 400.0, late):
            value = stepped.deal_progress(1, elapsed)
        fresh = module.DealScene(self._items(3), deck=QPointF(0.0, 0.0), elapsed=late)
        self.assertAlmostEqual(value, fresh.deal_progress(1))
        self.assertAlmostEqual(stepped.phase_at(late), fresh.phase_at())
        self.assertEqual(len(stepped.revealed), 3, "默认全部未翻开")

    def test_card_deal_item_is_frozen(self):
        item = _scene_module().CardDealItem(
            asset=_asset(), target_rect=QRectF(1.0, 2.0, 3.0, 4.0), index=0
        )
        with self.assertRaises(FrozenInstanceError):
            item.index = 1


class CardDealScenePaintTests(unittest.TestCase):
    """画法只看冻结输入：牌堆层数、裁剪、已翻开与空输入。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def _items(self, count: int, *, back_particles: bool = False):
        module = _scene_module()
        return [
            module.CardDealItem(
                asset=_asset(back_particles=back_particles),
                target_rect=QRectF(30.0 + index * 90.0, 40.0, 60.0, 100.0),
                index=index,
            )
            for index in range(count)
        ]

    @staticmethod
    def _render(scene, size=(400, 400)):
        image = QImage(size[0], size[1], QImage.Format_RGBA8888)
        image.fill(QColor(0, 0, 0, 0))
        # 宿主用自己的 rect() 当可见区域；这里给同一份边界，画法与运行时一致。
        if scene.bounds.isEmpty():
            scene.bounds = QRectF(0.0, 0.0, float(size[0]), float(size[1]))
        painter = QPainter(image)
        try:
            drawn = scene.paint(painter)
        finally:
            painter.end()
        return image, drawn

    def test_deck_stack_never_exceeds_declared_depth(self):
        module = _scene_module()
        for count in (1, 2, 3, 5):
            scene = module.DealScene(
                self._items(count), deck=QPointF(200.0, 340.0), elapsed=0.0
            )
            image, drawn = self._render(scene)
            self.assertEqual(
                drawn,
                min(count, module.DEAL_DECK_DEPTH),
                f"{count} 张牌在牌堆里只叠 {module.DEAL_DECK_DEPTH} 层",
            )
            self.assertGreater(image.pixelColor(200, 340).alpha(), 0, "牌堆中心应有牌背")

    def test_settled_cards_outside_the_clip_are_not_drawn(self):
        module = _scene_module()
        items = self._items(3)
        duration = module.DealScene(items, deck=QPointF(0.0, 0.0)).duration_ms()
        clipped = module.DealScene(
            items,
            deck=QPointF(200.0, 340.0),
            elapsed=duration,
            clip=QRectF(0.0, 0.0, 10.0, 10.0),
        )
        _image, drawn = self._render(clipped)
        self.assertEqual(drawn, 0, "裁剪区外一张也不画")
        unclipped = module.DealScene(items, deck=QPointF(200.0, 340.0), elapsed=duration)
        _image, drawn = self._render(unclipped)
        self.assertEqual(drawn, 3)

    def test_revealed_cards_are_left_to_the_page(self):
        module = _scene_module()
        items = self._items(3)
        duration = module.DealScene(items, deck=QPointF(0.0, 0.0)).duration_ms()
        scene = module.DealScene(
            items,
            deck=QPointF(200.0, 340.0),
            elapsed=duration,
            revealed=[True, True, True],
        )
        _image, drawn = self._render(scene)
        self.assertEqual(drawn, 0, "翻开的牌由页面恢复控件，场景不再画")

    def test_empty_scene_paints_nothing(self):
        module = _scene_module()
        scene = module.DealScene([], deck=QPointF(0.0, 0.0))
        image, drawn = self._render(scene)
        self.assertEqual(drawn, 0)
        self.assertEqual(scene.phase_at(), module.DEAL_PHASE_IDLE)
        self.assertEqual(scene.duration_ms(), 0.0)
        for point in ((10, 10), (200, 200), (390, 390)):
            self.assertEqual(image.pixelColor(*point).alpha(), 0)

    def test_painting_is_deterministic_and_draws_the_front_after_flip(self):
        module = _scene_module()
        items = [
            module.CardDealItem(
                asset=_asset(front=QColor(230, 30, 30)),
                target_rect=QRectF(30.0 + index * 90.0, 40.0, 60.0, 100.0),
                index=index,
            )
            for index in range(2)
        ]
        end = module.DealScene(items, deck=QPointF(200.0, 340.0)).duration_ms()
        first, _ = self._render(
            module.DealScene(items, deck=QPointF(200.0, 340.0), elapsed=end)
        )
        second, _ = self._render(
            module.DealScene(items, deck=QPointF(200.0, 340.0), elapsed=end)
        )
        self.assertEqual(
            bytes(first.constBits()),
            bytes(second.constBits()),
            "同一冻结输入画两次必须逐字节相同",
        )
        self.assertGreater(first.pixelColor(60, 90).red(), 200, "翻完的牌应露出资产正面")

    def test_back_particle_phase_uses_elapsed_and_card_index(self):
        module = _scene_module()
        scene = module.DealScene(
            self._items(3, back_particles=True),
            deck=QPointF(200.0, 340.0),
            elapsed=1000.0,
        )
        phases = [scene._back_particle_phase(index) for index in range(3)]
        self.assertTrue(all(0.0 <= phase < 1.0 for phase in phases))
        self.assertNotEqual(len(set(phases)), 1, "相邻两张牌粒子相位必须错开")
        shifted = module.DealScene(
            self._items(3, back_particles=True),
            deck=QPointF(200.0, 340.0),
            elapsed=1000.0 + module.PARTICLE_PERIOD_MS,
        )
        for index in range(3):
            self.assertAlmostEqual(
                shifted._back_particle_phase(index),
                scene._back_particle_phase(index),
                msg="粒子一轮之后相位回到同一位置",
            )


if __name__ == "__main__":
    unittest.main()
