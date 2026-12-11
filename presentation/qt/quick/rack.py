"""Publish the rack board's placement state to Qt Quick."""

from pathlib import Path

from PySide6.QtCore import QObject, Property, Signal, Slot, QUrl
from PySide6.QtGui import QGuiApplication

from ..instrument_card_model import instrument_picture_path

class RackBinding(QObject):
    changed = Signal()
    trayChanged = Signal()
    entryPendingChanged = Signal()
    entryRequested = Signal()

    @Property(int, constant=True)
    def dragDistance(self):
        return QGuiApplication.styleHints().startDragDistance()

    def __init__(self, page, parent):
        super().__init__(parent)
        self._page = page
        self._selected = ""
        self._tray = []
        page.presentation_changed.connect(self.refresh)
        self.refresh()

    @Slot()
    def refresh(self):
        if self._selected not in self._page.power_supply_ids():
            self._selected = ""
        slots = self._page.slot_assignments()
        tray = [key for key in self._page.power_supply_ids() if key not in slots]
        if self._tray != tray:
            self._tray = tray
            self.trayChanged.emit()
        self.changed.emit()

    @Property("QStringList", notify=trayChanged)
    def tray(self):
        return self._tray

    @Property("QVariantMap", notify=changed)
    def state(self):
        page = self._page
        slots = page.slot_assignments()
        supplies = page.power_supply_ids()
        occupants = {index: key for key, index in slots.items()}
        entries = page.board.rack_entries()
        signal = next((entry for entry in entries if entry.role_key == "signal_generator"), None)
        spectrum = next((entry for entry in entries if entry.role_key == "spectrum_analyzer"), None)
        assets = {
            "signal": self._picture_url(signal),
            "spectrum": self._picture_url(spectrum),
            "cable": self._asset_url("cable.png"),
        }
        return {
            "selected": self._selected,
            "editable": True,
            "slots": [occupants.get(i, "") for i in range(9)],
            "ready": page.all_supplies_placed(),
            "source": next((entry.code for entry in entries if entry.role_key == "signal_generator"), ""),
            "analyzer": next((entry.code for entry in entries if entry.role_key == "spectrum_analyzer"), ""),
            "driver": page.board._driver_enabled,
            "placed": len(slots),
            "total": len(supplies),
            "signalPicture": assets["signal"],
            "spectrumPicture": assets["spectrum"],
            "cablePicture": assets["cable"],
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
        return bool(getattr(self._page, "_quick_entry_pending", False))

    @Slot(result=bool)
    def consumeEntry(self):
        consume = getattr(self._page, "consume_quick_entry", None)
        pending = bool(consume()) if consume is not None else False
        self.entryPendingChanged.emit()
        return pending

    @Slot(str)
    def select(self, supply):
        if supply in self._page.power_supply_ids():
            self._selected = supply
            self.changed.emit()

    @Slot(int)
    def placeSelected(self, index):
        self.place(self._selected, index)

    @Slot(str, int)
    def place(self, supply, index):
        if not self.parent().isVisible() or self._page.window().isMinimized():
            return
        if supply in self._page.power_supply_ids() and -1 <= index < 9:
            self._selected = ""
            self._page.drop_supply(supply, index)
            self.changed.emit()

    @Slot(str)
    def request(self, action):
        page = self._page
        if not page.isVisible():
            return
        self._selected = ""
        if action == "back":
            page.back_requested.emit()
        elif action == "next" and page.all_supplies_placed():
            page.next_requested.emit()
        self.changed.emit()
