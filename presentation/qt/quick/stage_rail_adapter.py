"""Qt Quick 阶段条适配器：QObject 状态、QML 属性与主题。

本模块只承载与 QML 绑定的状态对象和主题字典，不导入 ``QuickHost``/``QWidget``；
QWidget 宿主在 :mod:`presentation.qt.quick.stage_rail`，由它加载 QML 并把本适配器
注入 ``StageRail.qml``。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtGui import QFont

from ..measurement_stage import StageDescriptor, StageState
from ..theme import base_font, card_status_font
from .theme import quick_theme


class StageItem(QObject):
    changed = Signal()

    def __init__(self, descriptor: StageDescriptor, parent: QObject) -> None:
        super().__init__(parent)
        self.descriptor = descriptor
        self.run_state = StageState.PENDING
        self.summary_text = ""
        self.stage_enabled = True

    @Property(str, constant=True)
    def key(self) -> str:
        return self.descriptor.key

    @Property(str, constant=True)
    def number(self) -> str:
        return f"{self.descriptor.order:02d}"

    @Property(str, constant=True)
    def title(self) -> str:
        return self.descriptor.title

    @Property(str, constant=True)
    def subtitle(self) -> str:
        return self.descriptor.subtitle

    @Property(bool, constant=True)
    def measurable(self) -> bool:
        return self.descriptor.kind is not None

    @Property(str, notify=changed)
    def stateName(self) -> str:
        return self.run_state.value

    @Property(str, notify=changed)
    def summary(self) -> str:
        return self.summary_text

    @Property(bool, notify=changed)
    def available(self) -> bool:
        return self.stage_enabled


class StageRailAdapter(QObject):
    stage_selected = Signal(str)
    current_changed = Signal()
    motion_changed = Signal()
    activity_changed = Signal()
    enabled_changed = Signal()

    def __init__(
        self, stages: tuple[StageDescriptor, ...], parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        if not stages:
            raise ValueError("阶段条至少需要一个阶段")
        self._indices = {stage.key: index for index, stage in enumerate(stages)}
        if len(self._indices) != len(stages):
            raise ValueError("阶段条的阶段 key 不能重复")
        self._items = [StageItem(stage, self) for stage in stages]
        self._current_index = -1
        self._animations_enabled = True
        self._host_visible = False
        self._host_enabled = True

    @Property("QVariantList", constant=True)
    def stages(self) -> list[StageItem]:
        # The delegates stay in place during updates, preserving keyboard focus.
        return self._items

    @Property(int, notify=current_changed)
    def currentIndex(self) -> int:
        return self._current_index

    @Property(bool, notify=motion_changed)
    def motionEnabled(self) -> bool:
        return self._animations_enabled and self._host_visible and self._host_enabled

    @Property(bool, notify=enabled_changed)
    def hostEnabled(self) -> bool:
        return self._host_enabled

    @Property(bool, notify=activity_changed)
    def hasActiveStage(self) -> bool:
        return any(
            item.stage_enabled and item.run_state is StageState.ACTIVE
            for item in self._items
        )

    @Slot(str)
    def requestStage(self, key: str) -> None:
        index = self._indices.get(key)
        if self.hostEnabled and index is not None and self._items[index].stage_enabled:
            self.stage_selected.emit(key)

    def _index(self, key: str) -> int:
        if not isinstance(key, str):
            raise TypeError("阶段 key 必须是字符串")
        return self._indices[key]

    def item(self, key: str) -> StageItem:
        return self._items[self._index(key)]

    def current_key(self) -> str | None:
        return self._items[self._current_index].key if self._current_index >= 0 else None

    def set_current(self, key: str | None) -> None:
        index = -1 if key is None else self._index(key)
        if index != self._current_index:
            self._current_index = index
            self.current_changed.emit()

    def set_state(self, key: str, state: StageState | str) -> None:
        item = self.item(key)
        if not isinstance(state, str):
            raise TypeError("state 必须是 StageState 或状态字符串")
        state = StageState(state)
        if state is StageState.DISABLED or not item.measurable:
            raise ValueError(f"阶段 {key!r} 不接受运行状态 {state.value!r}")
        if state is not item.run_state:
            was_active = self.hasActiveStage
            item.run_state = state
            item.changed.emit()
            if self.hasActiveStage != was_active:
                self.activity_changed.emit()

    def set_summary(self, key: str, text: str) -> None:
        item = self.item(key)
        if not isinstance(text, str):
            raise TypeError("摘要必须是字符串")
        if text != item.summary_text:
            item.summary_text = text
            item.changed.emit()

    def set_stage_enabled(self, key: str, enabled: bool) -> None:
        item = self.item(key)
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        if enabled != item.stage_enabled:
            was_active = self.hasActiveStage
            item.stage_enabled = enabled
            item.changed.emit()
            if self.hasActiveStage != was_active:
                self.activity_changed.emit()

    def animations_enabled(self) -> bool:
        return self._animations_enabled

    def set_animations_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        if enabled != self._animations_enabled:
            self._animations_enabled = enabled
            self.motion_changed.emit()

    def set_host_visible(self, visible: bool) -> None:
        if visible != self._host_visible:
            self._host_visible = visible
            self.motion_changed.emit()

    def set_host_enabled(self, enabled: bool) -> None:
        if enabled != self._host_enabled:
            self._host_enabled = enabled
            self.enabled_changed.emit()
            self.motion_changed.emit()


def stage_rail_theme() -> dict:
    """阶段条主题：颜色与字号与 QML 主题同源，动效时长取 ``MOTION_*`` 常量。

    ``titleFont`` / ``badgeFont`` / ``smallFont`` 是给 QML ``font:`` 属性用的字体对象，
    其余数值（圆角、时长）直接来自 :func:`quick_theme`，因此阶段条的指示块、呼吸点与
    切页过渡和 Widgets 入口的 ``measurement_stage_rail`` 用同一份时间轴。
    """
    theme = quick_theme()
    title = base_font()
    title.setWeight(QFont.Weight.DemiBold)
    badge = card_status_font()
    badge.setBold(True)
    return {
        **theme,
        "titleFont": title,
        "badgeFont": badge,
        "smallFont": card_status_font(),
        "slideMs": theme["motionStageMs"],
        "completionMs": theme["motionCompleteMs"],
        "pulseMs": theme["motionBreathMs"],
        "revealMs": theme["motionRevealMs"],
        "revealSlidePx": theme["motionSlidePx"],
    }
