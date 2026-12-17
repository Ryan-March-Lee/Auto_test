"""Wiring renderer behavior shared by the QML confirmation dialog."""

import os
import subprocess
import sys
import unittest

from presentation.qt.connection_diagram_model import dialog_size
from presentation.qt.quick.wiring_render import render_wiring

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class WiringRenderTests(unittest.TestCase):
    """Renderer is host-free and gives the native/QML hosts the same image."""

    def test_render_module_imports_without_widgets_or_hosts(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.quick.wiring_render; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')));",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["[]"])

    def test_both_paths_render_the_a3_baseline_sizes(self):
        expected = {1: (1200, 270, 920, 286), 2: (1300, 277, 920, 280)}
        for path, (width, height, dialog_width, dialog_height) in expected.items():
            with self.subTest(path=path):
                figure, frame, reason = render_wiring(f"cable_loss_path{path}")
                self.assertIsNone(reason)
                self.assertIsNotNone(frame)
                self.assertFalse(frame.isNull())
                self.assertEqual((frame.width(), frame.height()), (width, height))
                self.assertEqual(
                    dialog_size(figure, round_to_nearest=True),
                    (dialog_width, dialog_height),
                )

    def test_unknown_diagram_type_reports_reason_without_frame(self):
        figure, frame, reason = render_wiring("不存在的图")
        self.assertIsNotNone(reason)
        self.assertIn("未知的连接图类型", reason)
        self.assertIsNone(frame)
        self.assertEqual(list(figure.axes), [])

    def test_plot_and_renderer_share_the_single_agg_image_implementation(self):
        from presentation.qt.quick import agg_frame, plot

        self.assertIs(plot.agg_image, agg_frame.agg_image)
        self.assertIs(render_wiring.__globals__["agg_image"], agg_frame.agg_image)


if __name__ == "__main__":
    unittest.main()
