"""连接示意图生成逻辑归属与内容/输出回归（不渲染图像）。

生成逻辑归属 presentation 层（GUI “连接说明”对话框）。用例直接断言模块公开的
设备布局与标题数据来固定图内容，并通过替换图形对象验证 Base64 输出。

当前环境的 matplotlib/numpy 在构建图元与保存图像时可能原生崩溃，因此本文件不做真实
渲染；真实渲染由 ``tests/test_connection_diagrams_rendering.py`` 在可用环境中验证。
"""

import base64
import unittest
import warnings
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import matplotlib
from matplotlib import font_manager
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.ft2font import FT2Font

from presentation.qt import connection_diagrams as diagrams
from presentation.qt.connection_diagrams import ConnectionDiagram


# 每张图从左到右的接线链；同时定义了设备的插入顺序。
EXPECTED_CHAINS = {
    "cable_loss_path1": ["信号源", "线缆①", "线缆②", "频谱仪"],
    "cable_loss_path2": ["信号源", "线缆①", "线缆③", "线缆④", "线缆②", "频谱仪"],
    "cable_loss_path2_no_driver": ["信号源", "线缆①", "线缆④", "线缆②", "频谱仪"],
    "driver_mapping": ["信号源", "线缆①", "驱动功放", "线缆③", "衰减器", "线缆②", "频谱仪"],
    "amplifier_test": [
        "信号源", "线缆①", "驱动功放", "线缆③", "主功放", "线缆④", "衰减器",
        "线缆②", "频谱仪",
    ],
    "amplifier_test_no_driver": [
        "信号源", "线缆①", "主功放", "线缆④", "衰减器", "线缆②", "频谱仪",
    ],
}


class _FakeFigure:
    """记录 savefig 调用，替代真实 matplotlib Figure。"""

    def __init__(self, recorder, payload=b"\x89PNG\r\n\x1a\n"):
        self.recorder = recorder
        self.payload = payload

    def savefig(self, target, **_kwargs):
        self.recorder.append(target)
        if hasattr(target, "write"):
            target.write(self.payload)


class ConnectionDiagramContentTests(unittest.TestCase):
    def test_diagram_device_layout_matches_wiring_chain(self):
        self.assertEqual(
            set(diagrams.DIAGRAM_DEVICES), set(EXPECTED_CHAINS)
        )
        self.assertEqual(set(diagrams.DIAGRAM_TITLES), set(EXPECTED_CHAINS))
        for key, chain in EXPECTED_CHAINS.items():
            with self.subTest(diagram=key):
                # 设备顺序即接线顺序；标题只写这是哪张图，链路文字由图片承担。
                self.assertEqual(list(diagrams.DIAGRAM_DEVICES[key]), chain)
                lines = diagrams.DIAGRAM_TITLES[key].split("\n")
                self.assertEqual(len(lines), 1)
                self.assertIn("连接图", lines[0])

    def test_diagram_device_positions_are_pinned(self):
        expected_positions = {
            "cable_loss_path1": {
                "信号源": (1, 2), "线缆①": (3, 2), "线缆②": (5, 2),
                "频谱仪": (7, 2),
            },
            "cable_loss_path2": {
                "信号源": (1, 2), "线缆①": (2.2, 2), "线缆③": (3.4, 2),
                "线缆④": (4.6, 2), "线缆②": (6, 2), "频谱仪": (7.4, 2),
            },
            "amplifier_test": {
                "信号源": (1, 2), "线缆①": (2.2, 2), "驱动功放": (3.8, 2),
                "线缆③": (5.4, 2), "主功放": (7, 2), "线缆④": (8.6, 2),
                "衰减器": (10.2, 2), "线缆②": (11.4, 2), "频谱仪": (12.6, 2),
            },
            "amplifier_test_no_driver": {
                "信号源": (1, 2), "线缆①": (2.5, 2), "主功放": (4.5, 2),
                "线缆④": (6.5, 2), "衰减器": (8, 2), "线缆②": (9.5, 2),
                "频谱仪": (11, 2),
            },
        }
        for key, positions in expected_positions.items():
            with self.subTest(diagram=key):
                self.assertEqual(diagrams.DIAGRAM_DEVICES[key], positions)

    def test_every_diagram_keeps_devices_on_one_row(self):
        """所有仪器排在同一行，图里没有需要竖线拐弯的上下两行布局。"""
        for key, devices in diagrams.DIAGRAM_DEVICES.items():
            with self.subTest(diagram=key):
                self.assertEqual(len({y for _x, y in devices.values()}), 1)

    def test_no_driver_diagram_omits_driver_amplifier(self):
        self.assertNotIn("驱动功放", diagrams.DIAGRAM_DEVICES["amplifier_test_no_driver"])
        self.assertIn("驱动功放", diagrams.DIAGRAM_DEVICES["amplifier_test"])


class ConnectionDiagramAssetTests(unittest.TestCase):
    """电缆与仪器照片是运行时资源：文件必须存在，电缆按“接头不变形”切片。"""

    def test_declared_pictures_exist(self):
        names = {path.name for path in diagrams.PICTURE_FILES}
        self.assertIn("cable.png", names)
        self.assertIn("signal_source.png", names)
        self.assertIn("spectrum_analyzer.png", names)
        for path in diagrams.PICTURE_FILES:
            with self.subTest(picture=path.name):
                self.assertTrue(path.is_file(), f"缺少连接图图片: {path}")

    def test_cable_pieces_stretch_only_the_middle(self):
        wide = [length for _part, length in diagrams._cable_pieces(3.0, 0.1)]
        self.assertEqual(len(wide), 3)
        # 两端接头等长；加长间距只加长中段，接头不跟着拉长。
        self.assertAlmostEqual(wide[0], wide[2], places=6)
        self.assertGreater(wide[1], wide[0] * 2)

    def test_short_span_scales_the_whole_cable(self):
        narrow = [length for _part, length in diagrams._cable_pieces(0.2, 0.1)]
        self.assertAlmostEqual(sum(narrow), 0.2, places=6)
        self.assertAlmostEqual(narrow[0], narrow[2], places=6)

    def test_module_draws_no_arrow_markers(self):
        source = (
            Path(__file__).resolve().parents[2]
            / "presentation" / "qt" / "connection_diagrams.py"
        ).read_text(encoding="utf-8-sig")
        for marker in ("'r>'", '"r>"', "'>'"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, source)


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# 旧报表全局样式会留下的 rc 状态；接线图必须不继承它（Arial 缺中文字形）。
_REPORT_STYLE_RC = {
    "font.family": "sans-serif",
    "font.sans-serif": [
        "Arial", "DejaVu Sans", "Liberation Sans", "Bitstream Vera Sans", "sans-serif",
    ],
    "font.size": 14.399999999999999,
    "font.serif": ["Times New Roman", "DejaVu Serif"],
    "axes.unicode_minus": False,
    "axes.grid": True,
    "axes.edgecolor": ".8",
    "axes.labelcolor": ".15",
    "axes.linewidth": 1.25,
    "text.color": ".15",
}
_CLEAN_STYLE_RC = {
    "font.family": "sans-serif",
    "font.sans-serif": ["DejaVu Sans"],
    "font.size": 10.0,
    "axes.unicode_minus": True,
    "axes.grid": False,
    "text.color": "black",
}
_ALT_STYLE_RC = {
    "font.family": "serif",
    "font.sans-serif": ["DejaVu Sans"],
    "font.size": 8.0,
    "axes.unicode_minus": True,
    "text.color": "red",
}


def _rc_snapshot():
    return {key: repr(value) for key, value in matplotlib.rcParams.items()}


def _draw_and_save(figure):
    """真实绘图与保存，返回 RGBA、PNG 负载、阶段 rc 快照与缺字告警。"""
    canvas = FigureCanvasAgg(figure)
    before_draw = _rc_snapshot()
    with warnings.catch_warnings(record=True) as draw_warnings:
        warnings.simplefilter("always")
        canvas.draw()
    after_draw = _rc_snapshot()
    target = BytesIO()
    before_save = _rc_snapshot()
    with warnings.catch_warnings(record=True) as save_warnings:
        warnings.simplefilter("always")
        figure.savefig(target, format="png", dpi=100, bbox_inches="tight")
    after_save = _rc_snapshot()
    glyph_warnings = [
        str(item.message)
        for item in (*draw_warnings, *save_warnings)
        if str(item.message).startswith("Glyph ")
    ]
    return {
        "rgba": bytes(canvas.buffer_rgba()),
        "png": target.getvalue(),
        "before_draw": before_draw,
        "after_draw": after_draw,
        "before_save": before_save,
        "after_save": after_save,
        "glyph_warnings": glyph_warnings,
    }


def _text_artists(figure):
    for axis in figure.axes:
        if axis.title.get_text():
            yield "title", axis.title
        for artist in axis.texts:
            yield "text", artist


class ConnectionDiagramStyleTests(unittest.TestCase):
    def test_module_has_no_global_style_setter_or_rc_assignment(self):
        source = (
            Path(__file__).resolve().parents[2]
            / "presentation" / "qt" / "connection_diagrams.py"
        ).read_text(encoding="utf-8-sig")
        self.assertNotIn("configure_diagram_style", source)
        self.assertNotIn("_DIAGRAM_STYLE_CONFIGURED", source)
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "rcParams" in line and "=" in line:
                self.fail(f"模块仍写入全局 matplotlib 样式: {line}")

    def test_build_draw_and_save_leave_global_rc_unchanged(self):
        factories = (
            ConnectionDiagram.create_cable_loss_path1,
            ConnectionDiagram.create_cable_loss_path2,
            ConnectionDiagram.create_driver_mapping,
            ConnectionDiagram.create_amplifier_test,
            ConnectionDiagram.create_amplifier_test_no_driver,
            ConnectionDiagram.create_cable_loss_combined,
        )
        for factory in factories:
            with self.subTest(factory=factory.__name__):
                before_build = _rc_snapshot()
                figure = factory()
                self.assertEqual(_rc_snapshot(), before_build, "构造修改了全局 rc")
                result = _draw_and_save(figure)
                self.assertEqual(result["after_draw"], result["before_draw"], "draw 泄漏 rc")
                self.assertEqual(result["after_save"], result["before_save"], "save 泄漏 rc")
                self.assertTrue(result["png"].startswith(_PNG_SIGNATURE))
                self.assertEqual(result["glyph_warnings"], [])
                figure.clear()

    def test_text_artists_keep_explicit_cjk_font_sizes_and_glyphs(self):
        with matplotlib.rc_context(_REPORT_STYLE_RC):
            figure = ConnectionDiagram.create_amplifier_test()

        texts = list(_text_artists(figure))
        by_text = {artist.get_text(): (role, artist) for role, artist in texts}
        expected_labels = {
            diagrams.DIAGRAM_TITLES["amplifier_test"],
            "信号源", "频谱仪", "驱动功放", "主功放", "衰减器",
            "线缆①", "线缆②", "线缆③", "线缆④",
        }
        self.assertTrue(expected_labels.issubset(by_text), sorted(by_text))
        for role, artist in texts:
            text = artist.get_text()
            with self.subTest(text=text):
                props = artist.get_fontproperties()
                self.assertEqual(list(props.get_family()), ["sans-serif"])
                self.assertEqual(props.get_name(), "Microsoft YaHei")
                resolved = font_manager.findfont(props, fallback_to_default=True)
                self.assertIn(Path(resolved).name, {"msyh.ttc", "msyhbd.ttc"})
                font = FT2Font(resolved)
                missing = [
                    character
                    for character in text
                    if not character.isspace()
                    and font.get_char_index(ord(character)) == 0
                ]
                self.assertEqual(missing, [])
                if role == "title":
                    self.assertEqual(artist.get_fontsize(), 13.0)
                    self.assertEqual(artist.get_weight(), "bold")
                elif text.startswith("线缆"):
                    self.assertEqual(artist.get_fontsize(), 9.5)
                    self.assertEqual(artist.get_weight(), "normal")
                elif text in diagrams.DEVICE_PICTURE_FILES:
                    self.assertEqual(artist.get_fontsize(), 10.0)
                    self.assertEqual(artist.get_weight(), "bold")
                else:
                    self.assertEqual(artist.get_fontsize(), 10.5)
                    self.assertEqual(artist.get_weight(), "bold")
        figure.clear()

    def test_rendering_is_stable_across_report_style_order_and_late_draw(self):
        with matplotlib.rc_context(_CLEAN_STYLE_RC):
            reference_figure = ConnectionDiagram.create_amplifier_test()
            reference = _draw_and_save(reference_figure)

        # 接线图 → 报表样式 → 再接线图
        with matplotlib.rc_context(_REPORT_STYLE_RC):
            report_state_figure = ConnectionDiagram.create_amplifier_test()
            report_state = _draw_and_save(report_state_figure)
        with matplotlib.rc_context(_CLEAN_STYLE_RC):
            after_report_figure = ConnectionDiagram.create_amplifier_test()
            after_report = _draw_and_save(after_report_figure)

        # 先构造、返回后才在另一套全局样式下 draw/save
        with matplotlib.rc_context(_CLEAN_STYLE_RC):
            late_figure = ConnectionDiagram.create_amplifier_test()
        with matplotlib.rc_context(_ALT_STYLE_RC):
            late = _draw_and_save(late_figure)

        for name, rendered in (
            ("report-style", report_state),
            ("after-report", after_report),
            ("late-draw", late),
        ):
            with self.subTest(case=name):
                self.assertEqual(rendered["rgba"], reference["rgba"])
                self.assertEqual(rendered["glyph_warnings"], [])
                self.assertEqual(rendered["after_draw"], rendered["before_draw"])
                self.assertEqual(rendered["after_save"], rendered["before_save"])
        self.assertEqual(reference["glyph_warnings"], [])
        for figure in (reference_figure, report_state_figure, after_report_figure, late_figure):
            figure.clear()

    def test_render_wiring_overlay_path_keeps_rc_and_glyphs_under_report_style(self):
        from presentation.qt.quick.wiring_render import render_wiring

        with matplotlib.rc_context(_REPORT_STYLE_RC):
            before = _rc_snapshot()
            with warnings.catch_warnings(record=True) as captured:
                warnings.simplefilter("always")
                figure, frame, reason = render_wiring("amplifier_test")
            self.assertIsNone(reason)
            self.assertIsNotNone(frame)
            self.assertFalse(frame.isNull())
            self.assertEqual(_rc_snapshot(), before)
            glyph_warnings = [
                str(item.message)
                for item in captured
                if str(item.message).startswith("Glyph ")
            ]
            self.assertEqual(glyph_warnings, [])
        figure.clear()


class ConnectionDiagramOutputTests(unittest.TestCase):
    def test_save_figure_as_base64_returns_png_payload(self):
        recorded = []
        fake = _FakeFigure(recorded)
        with patch.object(diagrams.plt, "close", lambda *_args, **_kwargs: None):
            payload = ConnectionDiagram.save_figure_as_base64(fake)
        self.assertEqual(len(recorded), 1)
        self.assertTrue(payload.startswith("iVBOR"))
        self.assertTrue(base64.b64decode(payload).startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
