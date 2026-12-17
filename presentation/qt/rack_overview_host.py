"""QML 排布步骤的宿主：``RackOverview.qml`` 与排布状态绑定的窄装配。

原 Widgets 排布页已随 H9a 退役；排布场景、几何与卡片绘制继续由
:mod:`presentation.qt.rack_paint` / :mod:`presentation.qt.rack_layout` 提供，宿主只
负责把 QML 视图接到选择卡片、配置重建与窗口信号上。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from PySide6.QtCore import QMetaObject, QPoint, QPointF, QRect, QUrl, Qt, Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget

from domain.instruments.models import POWER_SUPPLY_ROLE

from .card_assets import render_card_front
from .config_form_bindings import (
    binding_address,
    effective_device_bindings,
    power_supply_bindings,
)
from .discovery_model import role_label
from .instrument_card_model import (
    CARD_HEIGHT,
    CARD_WIDTH,
    InstrumentCardData,
    card_row_plan,
    instrument_picture_path,
)
from .rack_layout import configured_power_supply_ids
from .rack_paint import RackCardEntry


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


class RackOverviewHost(QWidget):
    """整屏排布步骤的 QML 宿主，保留原页面公开的窄信号与摆位接口。"""

    next_requested = Signal()
    back_requested = Signal()
    presentation_changed = Signal()

    def __init__(
        self,
        parent: Any = None,
        *,
        editable: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("rackOverviewPage")
        self._editable = editable or (lambda: True)

        from .quick.host import QuickHost
        from .quick.rack import RackBinding

        self._quick_host = QuickHost(self)
        self._quick_host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._binding = RackBinding(self, self._quick_host)
        self._quick_view = self._quick_host
        self._quick_host.load_component("RackOverview.qml", {"form": self._binding})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._quick_host, 1)
        self._binding.changed.connect(self.presentation_changed.emit)
        self._binding.next_requested.connect(self.next_requested.emit)
        self._binding.back_requested.connect(self.back_requested.emit)

    # ---- 页面契约 ---------------------------------------------------------

    def is_editable(self) -> bool:
        return bool(self._editable())

    @property
    def state(self) -> dict[str, Any]:
        return self._binding.state

    @property
    def binding(self):
        return self._binding

    def refresh(self) -> None:
        self._binding.refresh()

    def _find_form_item(self, root, name: str):
        if root is None:
            return None
        stack = [root]
        while stack:
            item = stack.pop()
            if item.objectName() == name:
                return item
            stack.extend(item.childItems())
        return None

    def _settle_intro(self) -> None:
        root = self._quick_host.rootObject()
        if root is None:
            return
        QMetaObject.invokeMethod(root, "finishIntro")
        root.setProperty("introPlayed", True)
        root.setProperty("introProgress", 1)
        root.setProperty("headerProgress", 1)

    # ---- 入口与动作 -------------------------------------------------------

    def enter(
        self,
        entries: Iterable[RackCardEntry],
        *,
        driver_enabled: bool = True,
        animate: bool = True,
    ) -> None:
        entries = list(entries)
        root = self._quick_host.rootObject()
        if root is not None:
            root.setProperty(
                "hostEntryCards",
                self._flight_cards(entries) if animate else [],
            )
        self._binding.set_entries(
            entries, driver_enabled=driver_enabled, animate=animate
        )
        if not animate:
            self._settle_intro()

    def finish_transition(self) -> None:
        root = self._quick_host.rootObject()
        if root is not None and root.property("hostEntryFlight"):
            QMetaObject.invokeMethod(root, "finishHostEntry")
            return
        if root is not None and root.property("returning"):
            QMetaObject.invokeMethod(root, "finishHostReturn")
            return
        if root is not None and root.property("leavingNext"):
            root.setProperty("leavingNext", False)
            root.setProperty("finishProgress", 0)
            self._binding._selected = ""
            self.next_requested.emit()
            return
        self._settle_intro()

    def restore_after_next(self) -> None:
        root = self._quick_host.rootObject()
        if root is not None:
            root.setProperty("leavingNext", False)
            root.setProperty("finishProgress", 0)
            root.setProperty("returning", False)
        self._binding.refresh()

    def transition_running(self) -> bool:
        root = self._quick_host.rootObject()
        if root is None:
            return False
        return bool(root.property("introRunning") or root.property("returning"))

    def next_transition_running(self) -> bool:
        root = self._quick_host.rootObject()
        return bool(root.property("leavingNext")) if root is not None else False

    def _flight_cards(self, entries: Iterable[RackCardEntry]) -> list[dict[str, Any]]:
        """把进入条目冻结成 QML 飞行动画记录（宿主本地坐标）。"""
        cards: list[dict[str, Any]] = []
        for entry in entries:
            start = entry.start_rect_global
            if start.isEmpty():
                continue
            top_left = self._quick_host.mapFromGlobal(start.topLeft())
            path = instrument_picture_path(entry.role_key, entry.model)
            cards.append(
                {
                    "label": entry.code,
                    "role": entry.role_key,
                    "roleLabel": entry.role,
                    "model": entry.model,
                    "address": entry.address,
                    "selectable": True,
                    "picture": QUrl.fromLocalFile(str(path)) if path else "",
                    "supply": entry.code if entry.role_key == POWER_SUPPLY_ROLE else "",
                    "start": {
                        "x": float(top_left.x()),
                        "y": float(top_left.y()),
                        "width": float(start.width()),
                        "height": float(start.height()),
                    },
                }
            )
        return cards

    def _return_cards(self) -> list[dict[str, Any]]:
        return self._flight_cards(self._binding.rack_entries())

    def begin_back(self) -> None:
        """开始返回：动效开启且有卡片起点时先播 QML 返程动画再发信号。"""
        root = self._quick_host.rootObject()
        if root is not None and (
            root.property("returning") or root.property("leavingNext")
        ):
            return
        self._binding._selected = ""
        if root is None:
            self._binding.backNow()
            return
        root.setProperty("hostReturnCards", self._return_cards())
        QMetaObject.invokeMethod(root, "beginHostReturn")

    def request_back(self) -> None:
        self.begin_back()

    def request_next(self) -> None:
        if self.transition_running() or self.next_transition_running():
            return
        if self.is_editable() and not self.all_supplies_placed():
            return
        self._binding._selected = ""
        self.next_requested.emit()

    # ---- 摆位转发 ---------------------------------------------------------

    def power_supply_ids(self) -> tuple[str, ...]:
        return self._binding.power_supply_ids()

    def slot_of(self, supply_id: str) -> int | None:
        return self._binding.slot_of(supply_id)

    def slot_assignments(self) -> dict[str, int]:
        return self._binding.slot_assignments()

    def set_slot_assignments(self, assignments: Mapping[str, int] | None) -> None:
        self._binding.set_slot_assignments(assignments)

    def place_supply(self, supply_id: str, slot_index: int) -> None:
        self._binding.place_supply(supply_id, slot_index)

    def unplace_supply(self, supply_id: str) -> None:
        self._binding.unplace_supply(supply_id)

    def drop_supply(self, supply_id: str, slot_index: int | None) -> bool:
        return self._binding.drop_supply(supply_id, slot_index)

    def all_supplies_placed(self) -> bool:
        return self._binding.all_supplies_placed()

    def chain_labels(self) -> tuple[str, ...]:
        """排布链路里的功放标签：无驱放模式只剩 DUT。"""
        return ("Driver", "DUT") if self._binding._driver else ("DUT",)

    def power_tile_rects_global(self) -> dict[str, QRect]:
        root = self._quick_host.rootObject()
        rects: dict[str, QRect] = {}
        if root is None:
            return rects
        for supply_id in self._binding.power_supply_ids():
            item = self._find_form_item(root, "slot_" + supply_id)
            if item is None:
                item = self._find_form_item(root, "tray_" + supply_id)
            if item is None:
                continue
            top_left = item.mapToGlobal(QPointF(0.0, 0.0)).toPoint()
            width = max(1, int(round(item.width())))
            height = max(1, int(round(item.height())))
            rects[supply_id] = QRect(
                top_left,
                QPointF(top_left.x() + width, top_left.y() + height).toPoint(),
            )
        return rects

    # ---- 卡片入口 ---------------------------------------------------------

    @classmethod
    def entries_from_cards(cls, cards: Sequence[Any]) -> list[RackCardEntry]:
        entries: list[RackCardEntry] = []
        for card in cards:
            data = getattr(card, "data", None)
            if not isinstance(data, InstrumentCardData):
                continue
            width = int(card.width()) or CARD_WIDTH
            height = int(card.height()) or CARD_HEIGHT
            selected = replace(data, checked=True)
            power = data.role_key == POWER_SUPPLY_ROLE
            if not power:
                width, height = CARD_WIDTH, CARD_HEIGHT
            front = render_card_front(
                selected,
                width=width,
                height=height,
                device_pixel_ratio=float(card.devicePixelRatioF()) or 1.0,
                include_code=not power,
            )
            code_row = card_row_plan(selected, width, height).code if power else None
            top_left = card.mapToGlobal(QPoint(0, 0))
            entries.append(
                RackCardEntry(
                    role_key=data.role_key,
                    code=data.code or data.heading,
                    front=front,
                    start_rect_global=QRect(top_left, card.size()),
                    code_row=code_row,
                    model=data.model,
                    role=data.role,
                    address=data.address,
                )
            )
        return entries

    @classmethod
    def entries_from_configuration(cls, config: Any) -> list[RackCardEntry]:
        if not isinstance(config, Mapping):
            return []
        bindings = effective_device_bindings(config)
        instruments = config.get("instruments")
        instruments = instruments if isinstance(instruments, Mapping) else {}
        entries: list[RackCardEntry] = []
        for role_key in ("signal_generator", "spectrum_analyzer"):
            record = bindings.get(role_key) if isinstance(bindings, Mapping) else None
            record = record if isinstance(record, Mapping) else {}
            instrument = instruments.get(role_key)
            instrument = instrument if isinstance(instrument, Mapping) else {}
            entry = cls._entry_from_records(role_key, record, instrument)
            if entry is not None:
                entries.append(entry)

        records = power_supply_bindings(bindings) if isinstance(bindings, Mapping) else {}
        supplies = instruments.get("power_supplies")
        supplies = supplies if isinstance(supplies, Mapping) else {}
        for supply_id in configured_power_supply_ids(config):
            record = records.get(supply_id)
            record = record if isinstance(record, Mapping) else {}
            instrument = supplies.get(supply_id)
            instrument = instrument if isinstance(instrument, Mapping) else {}
            entry = cls._entry_from_records(
                POWER_SUPPLY_ROLE, record, instrument, supply_id=supply_id
            )
            if entry is not None:
                entries.append(entry)
        return entries

    @classmethod
    def _entry_from_records(
        cls,
        role_key: str,
        record: Mapping[str, Any],
        instrument: Mapping[str, Any],
        *,
        supply_id: str | None = None,
    ) -> RackCardEntry | None:
        model = _text(record.get("model")) or _text(instrument.get("model"))
        label = _text(record.get("label")) or _text(instrument.get("label"))
        full_code = _text(record.get("full_code")) or _text(instrument.get("full_code"))
        address = binding_address(record) or _text(record.get("last_ip"))
        if not address:
            address = _text(instrument.get("address"))
        code = supply_id or label or full_code or model
        if not code and not model and not address:
            return None
        power = role_key == POWER_SUPPLY_ROLE
        data = InstrumentCardData(
            heading=code or role_label(role_key),
            code=code,
            model=model,
            role=role_label(role_key),
            role_key=role_key,
            address=address,
            checked=True,
            picture_path=instrument_picture_path(
                POWER_SUPPLY_ROLE if power else role_key, model
            ),
        )
        selected = replace(data, checked=True)
        front = render_card_front(
            selected,
            width=CARD_WIDTH,
            height=CARD_HEIGHT,
            device_pixel_ratio=1.0,
            include_code=not power,
        )
        code_row = card_row_plan(selected, CARD_WIDTH, CARD_HEIGHT).code if power else None
        return RackCardEntry(
            role_key=role_key,
            code=code,
            front=front,
            start_rect_global=QRect(),
            code_row=code_row,
            model=model,
            role=role_label(role_key),
            address=address,
        )


__all__ = ["RackOverviewHost"]
