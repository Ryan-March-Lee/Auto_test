"""测量页左栏的运行控制台：运行事实 + 前置检查。

P0–P2 之后左栏仍是“按钮 + 空档 + 折叠日志”：用户看得到操作，却看不到这次运行属于
哪次、结果会落到哪里、开始测量前还缺什么。本模块把这些**页面已经知道的事实**排成
一块紧凑的控制台，放在左栏顶部、测量控制面上方：

- 运行时间（本地时间）、运行目录；
- 前置检查：执行会话、校准输入、接线与归档位置，每行一个 LED；
- 状态只有三种，且都不伪造测量结论：``READY``（已满足）、``WAITING``（还缺）、
  ``OPTIONAL``（这一步不使用或只能在开始时确认）。

原始 ``run_id``（``<UTC 时间戳>_<随机串>``）只作为审计标识：日常界面把它折成本地
开始时间，完整值留在 tooltip 与日志/报告里，不再让用户面对一串只有程序友好的字符。
运行目录同理只显示“已创建 / 等待运行 / 未配置”，完整路径放在 tooltip。

控制台只读：不连接 controller、不启动测量、不读文件、不弹窗。所有值都来自页面构造
时注入的 provder 与页面自己保存的选择；LED 表达的是页面**现有判据**，不是第二套
测量状态机。颜色与字号全部由 :mod:`presentation.qt.theme` 的
``consoleFactLabel`` / ``consoleFactValue`` / ``consoleCheckLabel`` /
``consoleCheckDetail`` / ``consoleLed`` 选择器给出。
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .measurement_console_model import (
    CheckState,
    ConsoleCheck,
    run_started_text,
)
from .measurement_surface import (
    CONTROL_SURFACE,
    build_surface,
    hairline,
    section_caption,
)

__all__ = [
    "MeasurementRunConsole",
]


class MeasurementRunConsole(QWidget):
    """左栏控制台：只排版页面已经取好的运行事实与检查结论。"""

    #: 前置检查最多五行，超出的调用方错误直接报出来，避免静默丢行。
    MAX_CHECKS = 5

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.surface = build_surface(CONTROL_SURFACE, title="运行控制台")
        outer.addWidget(self.surface)
        content = self.surface.layout()

        self._facts = QGridLayout()
        self._facts.setContentsMargins(0, 0, 0, 0)
        self._facts.setHorizontalSpacing(10)
        self._facts.setVerticalSpacing(2)
        self._run_caption, self._run_value = self._add_fact(0, "运行时间")
        # 测试模式由工作台页头右侧的徽标常驻展示，这里不再重复一行。
        self._directory_caption, self._directory_value = self._add_fact(
            1, "运行目录"
        )
        content.addLayout(self._facts)

        content.addWidget(hairline())
        content.addWidget(section_caption("前置检查"))
        self._checks_grid = QGridLayout()
        self._checks_grid.setContentsMargins(0, 0, 0, 0)
        self._checks_grid.setHorizontalSpacing(8)
        self._checks_grid.setVerticalSpacing(2)
        content.addLayout(self._checks_grid)

        self._check_rows: list[tuple[QLabel, QLabel, QLabel]] = []
        self._checks: tuple[ConsoleCheck, ...] = ()

        self.set_run_facts(run_id=None, archive=None, archive_configured=False)
        self.set_checks(())

    # ---- 构建 ---------------------------------------------------------------

    def _add_fact(self, row: int, caption: str) -> tuple[QLabel, QLabel]:
        label = QLabel(caption, self.surface)
        label.setObjectName("consoleFactLabel")
        label.setTextFormat(Qt.TextFormat.PlainText)
        value = QLabel("", self.surface)
        value.setObjectName("consoleFactValue")
        value.setTextFormat(Qt.TextFormat.PlainText)
        value.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        value.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        value.setMinimumWidth(0)
        self._facts.addWidget(label, row, 0)
        self._facts.addWidget(value, row, 1)
        return label, value

    # ---- 运行事实 -----------------------------------------------------------

    def set_run_facts(
        self,
        *,
        run_id: str | None,
        archive: str | None,
        archive_configured: bool = True,
    ) -> None:
        """写入运行时间与运行目录。

        ``run_id`` 是内部审计标识：这里只把它折成本地开始时间，完整值放进 tooltip。
        运行目录同理只显示可用状态，完整路径放进 tooltip，避免用户面对一串目录名。
        """
        for name, value in (("run_id", run_id), ("archive", archive)):
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} 必须是字符串或 None")
        if not isinstance(archive_configured, bool):
            raise TypeError("归档配置状态必须是 bool")

        cleaned_run = run_id.strip() if isinstance(run_id, str) else ""
        if cleaned_run:
            self._run_value.setText(
                run_started_text(cleaned_run) or "已连接运行"
            )
        else:
            self._run_value.setText("未连接")
        self._run_value.setToolTip(cleaned_run)

        cleaned_archive = archive.strip() if isinstance(archive, str) else ""
        if cleaned_archive:
            self._directory_value.setText("已创建")
            self._directory_value.setToolTip(cleaned_archive)
        elif archive_configured:
            self._directory_value.setText("等待运行")
            self._directory_value.setToolTip("")
        else:
            self._directory_value.setText("未配置")
            self._directory_value.setToolTip("")

    def run_time_text(self) -> str:
        """运行时间的显示文本；未连接或无法解析时是状态文案。"""
        return self._run_value.text()

    def run_id_tooltip(self) -> str:
        """完整运行标识；读取只读展示状态。"""
        return self._run_value.toolTip()

    def directory_text(self) -> str:
        """运行目录的显示文本；完整路径在 tooltip。"""
        return self._directory_value.text()

    # ---- 前置检查 -----------------------------------------------------------

    def set_checks(self, checks: Sequence[ConsoleCheck]) -> None:
        """写入前置检查；行控件复用，多余行隐藏。"""
        if isinstance(checks, (str, bytes)) or not isinstance(checks, Sequence):
            raise TypeError("前置检查必须是 ConsoleCheck 序列")
        validated: list[ConsoleCheck] = []
        for check in checks:
            if not isinstance(check, ConsoleCheck):
                raise TypeError("前置检查必须是 ConsoleCheck 序列")
            validated.append(check)
        if len(validated) > self.MAX_CHECKS:
            raise ValueError(f"前置检查最多 {self.MAX_CHECKS} 行")
        self._checks = tuple(validated)
        while len(self._check_rows) < len(validated):
            self._add_check_row()
        for index, (led, label, detail) in enumerate(self._check_rows):
            if index < len(validated):
                check = validated[index]
                self._apply_led(led, check.state)
                label.setText(check.label)
                detail.setText(check.detail)
                led.show()
                label.show()
                detail.show()
            else:
                led.hide()
                label.hide()
                detail.hide()

    def checks(self) -> tuple[ConsoleCheck, ...]:
        """当前写入的前置检查（只读）。"""
        return self._checks

    def check_state(self, label: str) -> CheckState | None:
        """按标签取检查状态；不存在时返回 ``None``。"""
        for check in self._checks:
            if check.label == label:
                return check.state
        return None

    def _add_check_row(self) -> None:
        row = len(self._check_rows)
        led = QLabel(self.surface)
        led.setObjectName("consoleLed")
        led.setFixedSize(8, 8)
        led.setProperty("tone", CheckState.OPTIONAL.value)
        led.setAccessibleName("前置检查状态")
        label = QLabel("", self.surface)
        label.setObjectName("consoleCheckLabel")
        label.setTextFormat(Qt.TextFormat.PlainText)
        detail = QLabel("", self.surface)
        detail.setObjectName("consoleCheckDetail")
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        detail.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        detail.setMinimumWidth(0)
        self._checks_grid.addWidget(led, row, 0)
        self._checks_grid.addWidget(label, row, 1)
        self._checks_grid.addWidget(detail, row, 2)
        self._checks_grid.setColumnStretch(1, 1)
        self._check_rows.append((led, label, detail))

    @staticmethod
    def _apply_led(led: QLabel, state: CheckState) -> None:
        if led.property("tone") != state.value:
            led.setProperty("tone", state.value)
            led.style().unpolish(led)
            led.style().polish(led)
            led.update()
