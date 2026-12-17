"""Publish the rack board's placement state to Qt Quick.

The binding owns the placement state for the embedded QML rack host and
publishes it to ``RackOverview.qml``. Placement rules remain in
:mod:`presentation.qt.rack_layout`; card painting and entry data remain in
:mod:`presentation.qt.rack_paint`.
"""

from pathlib import Path

from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication

from domain.instruments.models import POWER_SUPPLY_ROLE

from ..instrument_card_model import instrument_picture_path
from ..rack_layout import SLOT_COUNT, move_rack_supply, valid_rack_slots
from .rack_session import RackSession


class RackBinding(QObject):
    changed = Signal()
    trayChanged = Signal()
    entryPendingChanged = Signal()
    entryRequested = Signal()
    next_requested = Signal()
    back_requested = Signal()

    @Property(int, constant=True)
    def dragDistance(self):
        return QGuiApplication.styleHints().startDragDistance()

    def __init__(self, host, parent):
        super().__init__(parent)
        self._host = host
        self._entries = []
        self._power_ids = []
        self._slots = {}
        self._driver = True
        self._selected = ""
        self._tray = []
        self._entry_pending = False

    @Slot()
    def refresh(self):
        self._sync()

    def _sync(self):
        tray = [key for key in self._power_ids if key not in self._slots]
        if self._selected not in self._power_ids:
            self._selected = ""
        if self._tray != tray:
            self._tray = tray
            self.trayChanged.emit()
        self.changed.emit()

    @Property("QStringList", notify=trayChanged)
    def tray(self):
        return self._tray

    @Property("QVariantMap", notify=changed)
    def state(self):
        slots = self._slots
        supplies = self._power_ids
        occupants = {index: key for key, index in slots.items()}
        entries = self._entries
        signal = next((entry for entry in entries if entry.role_key == "signal_generator"), None)
        spectrum = next((entry for entry in entries if entry.role_key == "spectrum_analyzer"), None)
        cable = RackSession.cable_geometry()
        return {
            "selected": self._selected,
            "editable": self._host.is_editable(),
            "slots": [occupants.get(i, "") for i in range(SLOT_COUNT)],
            "ready": self.all_supplies_placed(),
            "source": next((entry.code for entry in entries if entry.role_key == "signal_generator"), ""),
            "analyzer": next((entry.code for entry in entries if entry.role_key == "spectrum_analyzer"), ""),
            "driver": self._driver,
            "placed": len(slots),
            "total": len(supplies),
            "signalPicture": self._picture_url(signal),
            "spectrumPicture": self._picture_url(spectrum),
            "cablePicture": self._asset_url("cable.png"),
            "cableSource": {
                "left": cable[0], "top": cable[1],
                "width": cable[2], "height": cable[3],
            },
            "sourceModel": signal.model if signal else "",
            "sourceRole": signal.role if signal else "信号发生器",
            "sourceAddress": signal.address if signal else "",
            "analyzerModel": spectrum.model if spectrum else "",
            "analyzerRole": spectrum.role if spectrum else "频谱分析仪",
            "analyzerAddress": spectrum.address if spectrum else "",
        }

    @staticmethod
    def _picture_url(entry):
        if entry is None:
            return QUrl()
        path = instrument_picture_path(entry.role_key, entry.model)
        return QUrl.fromLocalFile(str(path)) if path else QUrl()

    @staticmethod
    def _asset_url(name):
        assets = Path(__file__).resolve().parents[3] / "assets"
        path = assets / "instrument_pic" / name if name in (
            "signal_source.png", "spectrum_analyzer.png"
        ) else assets / name
        return QUrl.fromLocalFile(str(path))

    @Property(bool, notify=entryPendingChanged)
    def entryPending(self):
        return bool(self._entry_pending)

    @Slot(result=bool)
    def consumeEntry(self):
        pending = bool(self._entry_pending)
        self._entry_pending = False
        self.entryPendingChanged.emit()
        return pending

    def set_entries(self, entries, *, driver_enabled, animate):
        self._entries = list(entries)
        self._power_ids = []
        for entry in self._entries:
            if entry.role_key == POWER_SUPPLY_ROLE and entry.code and entry.code not in self._power_ids:
                self._power_ids.append(entry.code)
        self._driver = bool(driver_enabled)
        self._slots = {}
        self._selected = ""
        self._entry_pending = bool(animate and self._entries)
        self._tray = []
        self._sync()
        self.entryPendingChanged.emit()
        if self._entry_pending:
            self.entryRequested.emit()

    # ---- placement --------------------------------------------------------

    def power_supply_ids(self):
        return tuple(self._power_ids)

    def rack_entries(self):
        return tuple(self._entries)

    def slot_of(self, supply_id):
        return self._slots.get(supply_id)

    def slot_assignments(self):
        return dict(self._slots)

    def slots(self):
        return dict(self._slots)

    def set_slot_assignments(self, assignments):
        self._slots = valid_rack_slots(assignments, self._power_ids)
        self._sync()

    def placed_count(self):
        return len(self._slots)

    def all_supplies_placed(self):
        return len(self._slots) == len(self._power_ids)

    def place_supply(self, supply_id, slot_index):
        if not self._host.is_editable():
            return
        if supply_id not in self._power_ids:
            raise ValueError(f"不是本页的电源：{supply_id!r}")
        index = int(slot_index)
        if not 0 <= index < SLOT_COUNT:
            raise ValueError(f"格位下标必须在 0..{SLOT_COUNT - 1}：{slot_index!r}")
        if self._slots.get(supply_id) == index:
            return
        move_rack_supply(self._slots, supply_id, index)
        self._sync()

    def unplace_supply(self, supply_id):
        if not self._host.is_editable():
            return
        if self._slots.pop(supply_id, None) is not None:
            self._sync()

    def drop_supply(self, supply_id, slot_index):
        if not self._host.is_editable() or supply_id not in self._power_ids:
            return False
        if slot_index is None:
            return False
        if slot_index < 0:
            self.unplace_supply(supply_id)
        else:
            self.place_supply(supply_id, slot_index)
        return True

    # ---- QML slots --------------------------------------------------------

    @Slot(str)
    def select(self, supply):
        if not self._host.is_editable():
            return
        if supply in self._power_ids:
            self._selected = supply
            self.changed.emit()

    @Slot(int)
    def placeSelected(self, index):
        self.place(self._selected, index)

    @Slot(str, int)
    def place(self, supply, index):
        if not self.parent().isVisible() or self._host.window().isMinimized():
            return
        if not self._host.is_editable():
            return
        if supply in self._power_ids and -1 <= index < SLOT_COUNT:
            self._selected = ""
            self.drop_supply(supply, index)
            self.changed.emit()

    @Slot(str)
    def request(self, action):
        if not self.parent().isVisible() or self._host.window().isMinimized():
            return
        self._selected = ""
        if action == "back":
            self._host.begin_back()
        elif action == "next" and (
            not self._host.is_editable() or self.all_supplies_placed()
        ):
            self.next_requested.emit()
        self.changed.emit()

    @Slot()
    def backNow(self):
        """返回动画结束（或动效关闭）时真正发出离开信号。"""
        self._selected = ""
        self.back_requested.emit()
        self.changed.emit()


__all__ = ["RackBinding"]
