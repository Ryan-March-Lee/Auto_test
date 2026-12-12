"""Render a connection diagram to an Agg image for both wiring hosts.

The renderer owns the Agg canvas and the failure reason only. It deliberately
imports neither ``QDialog`` nor ``QuickHost``: the native confirmation window
and the QML overlay each consume the same ``(figure, frame, reason)`` result.
"""

from matplotlib.backends.backend_agg import FigureCanvasAgg

from ..connection_diagram_model import build_diagram
from .agg_frame import agg_image


def render_wiring(diagram_type):
    figure, reason = build_diagram(diagram_type)
    frame = None
    if reason is None:
        try:
            canvas = FigureCanvasAgg(figure)
            canvas.draw()
            frame = agg_image(canvas)
            if frame.isNull():
                reason = "连接图渲染失败：图像为空"
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            reason = f"连接图渲染失败: {error}"
    return figure, frame, reason
