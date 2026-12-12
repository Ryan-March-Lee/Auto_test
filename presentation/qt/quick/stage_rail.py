"""Qt Quick 阶段条 QWidget 宿主。

QObject 状态、QML 属性与主题在 :mod:`presentation.qt.quick.stage_rail_adapter`；
本模块只负责加载 ``StageRail.qml`` 并把适配器注入，供 Widgets 工作台装配。
"""

from __future__ import annotations

from math import ceil

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import QSizePolicy, QWidget

from ..measurement_stage import MEASUREMENT_STAGES, StageDescriptor, StageState
from .host import QuickHost
from .stage_rail_adapter import StageRailAdapter, stage_rail_theme

__all__ = ["QuickStageRail"]


class QuickStageRail(QuickHost):
    stage_selected = Signal(str)

    def __init__(
        self,
        stages: tuple[StageDescriptor, ...] = MEASUREMENT_STAGES,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.adapter = StageRailAdapter(stages, self)
        self.adapter.set_host_enabled(self.isEnabled())
        self.adapter.stage_selected.connect(self.stage_selected)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.load_component("StageRail.qml", {
            "adapter": self.adapter, "theme": stage_rail_theme(),
        })
        root = self.rootObject()
        if root is None:
            errors = "\n".join(error.toString() for error in self.errors())
            raise RuntimeError(f"无法加载测量工作台 QML 阶段条：{errors}")
        root.implicitWidthChanged.connect(self._sync_size_constraints)
        root.implicitHeightChanged.connect(self._sync_size_constraints)
        self._sync_size_constraints()

    def _sync_size_constraints(self) -> None:
        root = self.rootObject()
        self.setMinimumWidth(ceil(root.implicitWidth()))
        self.setFixedHeight(ceil(root.implicitHeight()))

    def current_key(self) -> str | None:
        return self.adapter.current_key()

    def state_for(self, key: str) -> StageState:
        return self.adapter.item(key).run_state

    def display_state_for(self, key: str) -> StageState:
        return self.state_for(key) if self.is_stage_enabled(key) else StageState.DISABLED

    def participates_in_run(self, key: str) -> bool:
        return self.adapter.item(key).measurable

    def summary_for(self, key: str) -> str:
        return self.adapter.item(key).summary_text

    def is_stage_enabled(self, key: str) -> bool:
        return self.adapter.item(key).stage_enabled and self.adapter.hostEnabled

    def animations_enabled(self) -> bool:
        return self.adapter.animations_enabled()

    def set_current(self, key: str | None) -> None:
        self.adapter.set_current(key)

    def set_state(self, key: str, state: StageState | str) -> None:
        self.adapter.set_state(key, state)

    def set_summary(self, key: str, text: str) -> None:
        self.adapter.set_summary(key, text)

    def set_stage_enabled(self, key: str, enabled: bool) -> None:
        self.adapter.set_stage_enabled(key, enabled)

    def set_animations_enabled(self, enabled: bool) -> None:
        self.adapter.set_animations_enabled(enabled)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self.adapter.set_host_visible(True)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.adapter.set_host_visible(False)
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            self.adapter.set_host_enabled(self.isEnabled())
