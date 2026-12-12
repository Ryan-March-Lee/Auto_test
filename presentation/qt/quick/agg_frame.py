"""Convert a matplotlib Agg canvas into the QImage consumed by Quick image providers."""

from matplotlib.backends.backend_agg import FigureCanvasAgg
from PySide6.QtGui import QImage


def agg_image(canvas: FigureCanvasAgg) -> QImage:
    width, height = canvas.get_width_height()
    return QImage(
        canvas.buffer_rgba(), width, height, width * 4, QImage.Format.Format_RGBA8888
    ).copy()
