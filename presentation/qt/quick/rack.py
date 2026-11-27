"""Publish the rack board's placement state to Qt Quick."""

from PySide6.QtCore import QObject, Property, Signal, Slot

class RackBinding(QObject):
    changed = Signal()
    trayChanged = Signal()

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
        return {
            "selected": self._selected,
            "slots": [occupants.get(i, "") for i in range(9)],
            "ready": page.all_supplies_placed(),
            "source": next((entry.code for entry in entries if entry.role_key == "signal_generator"), ""),
            "analyzer": next((entry.code for entry in entries if entry.role_key == "spectrum_analyzer"), ""),
            "driver": page.board._driver_enabled,
            "placed": len(slots),
            "total": len(supplies),
        }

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
