"""Rack presentation for the independent wizard."""

from PySide6.QtCore import QObject, Property, Signal, Slot

from ..config_form_bindings import effective_device_bindings, power_supply_bindings
from ..rack_layout import SLOT_COUNT, move_rack_supply, valid_rack_slots


class RackSession(QObject):
    changed = Signal()
    trayChanged = Signal()

    def __init__(self, wizard):
        super().__init__(wizard)
        self.wizard = wizard
        self._bindings = {}
        self._supplies = ()
        self._slots = {}
        self._selected = ""
        self._tray = []
        self._driver = False

    def load(self, config, slots=None, *, supply_ids=None):
        self._bindings = effective_device_bindings(config)
        self._supplies = tuple(power_supply_bindings(self._bindings) if supply_ids is None else supply_ids)
        self._slots = valid_rack_slots(slots, self._supplies)
        self._selected = ""
        self._driver = bool(config.get("driver_mode", {}).get("enabled"))
        self._sync()

    def slots(self):
        return dict(self._slots)

    def _sync(self):
        tray = [supply for supply in self._supplies if supply not in self._slots]
        if tray != self._tray:
            self._tray = tray
            self.trayChanged.emit()
        self.changed.emit()

    @Property("QStringList", notify=trayChanged)
    def tray(self):
        return self._tray

    @Property("QVariantMap", notify=changed)
    def state(self):
        occupants = {slot: supply for supply, slot in self._slots.items()}
        return {
            "selected": self._selected, "driver": self._driver,
            "slots": [occupants.get(index, "") for index in range(SLOT_COUNT)],
            "source": self._label("signal_generator"), "analyzer": self._label("spectrum_analyzer"),
            "placed": len(self._slots), "total": len(self._supplies),
            "ready": len(self._slots) == len(self._supplies),
        }

    def _label(self, role):
        binding = self._bindings.get(role, {})
        return binding.get("label") or binding.get("model") or ""

    @Slot(str)
    def select(self, supply):
        if self.wizard.page == "rack" and supply in self._supplies:
            self._selected = supply
            self.changed.emit()

    @Slot(str, int)
    def place(self, supply, index):
        if self.wizard.page == "rack" and supply in self._supplies and -1 <= index < SLOT_COUNT:
            move_rack_supply(self._slots, supply, index)
            self._selected = ""
            self._sync()

    @Slot(int)
    def placeSelected(self, index):
        self.place(self._selected, index)

    @Slot(str)
    def request(self, action):
        if self.wizard.page != "rack":
            return
        if action == "back":
            self.wizard.show_page("discovery")
        elif action == "next" and self.state["ready"]:
            self.wizard.accept_rack()
