"""连接说明对话框：按需渲染连接示意图。

连接图是可选能力（依赖 matplotlib 绘图实现），因此图渲染失败不会抛出到窗口：
对话框退化为空图并在窗口内给出原因，同时把原因写入日志。图类型选择、构建与
尺寸计算由 :mod:`connection_diagram_model` 提供，本模块只保留 QDialog 宿主。
"""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas

from .connection_diagram_model import (
    VIEW_ONLY_DIAGRAM_TITLES,
    VIEW_ONLY_DIAGRAM_TYPES,
    build_diagram,
    dialog_size,
)
from .theme import set_button_variant


class ConnectionDialog(QDialog):
    """连接图对话框：单张图用于现场接线确认，只读预览只用于查看。

    单张连接图不可用（可选依赖缺失、图工厂失败或未知图类型）时**禁用确认按钮**：
    看不到接线图就确认接线等于绕过现场核对，只允许取消。只读预览没有确认语义，只提供
    关闭按钮，因此渲染失败也允许关闭窗口。
    """

    def __init__(self, diagram_type: str, parent: Any = None) -> None:
        super().__init__(parent)
        self.view_only = diagram_type in VIEW_ONLY_DIAGRAM_TYPES
        self.setWindowTitle(
            VIEW_ONLY_DIAGRAM_TITLES[diagram_type] if self.view_only else "连接说明"
        )
        self.setModal(True)
        self.figure, self.unavailable_reason = build_diagram(diagram_type)
        self.resize(*dialog_size(self.figure))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(12)
        layout.addWidget(FigureCanvas(self.figure), 1)
        if self.unavailable_reason:
            hint = (
                ""
                if self.view_only
                else "\n连接图不可用时不能确认接线，请先修复后重新打开该对话框。"
            )
            reason_label = QLabel(f"{self.unavailable_reason}{hint}")
            reason_label.setWordWrap(True)
            reason_label.setProperty("tone", "danger")
            layout.addWidget(reason_label)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        if self.view_only:
            self.close_btn = QPushButton("关闭")
            set_button_variant(self.close_btn, "primary")
            self.close_btn.clicked.connect(self.accept)
            buttons.addStretch(1)
            buttons.addWidget(self.close_btn)
        else:
            self.cancel_btn = QPushButton("取消")
            set_button_variant(self.cancel_btn, "secondary")
            self.ok_btn = QPushButton("我已正确连接")
            set_button_variant(self.ok_btn, "primary")
            self.cancel_btn.clicked.connect(self.reject)
            self.ok_btn.clicked.connect(self.accept)
            self.ok_btn.setEnabled(self.unavailable_reason is None)
            buttons.addStretch(1)
            buttons.addWidget(self.cancel_btn)
            buttons.addWidget(self.ok_btn)
        layout.addLayout(buttons)


__all__ = ["ConnectionDialog"]
