"""Rack presentation for the independent wizard."""

from pathlib import Path

from PySide6.QtCore import QObject, Property, Signal, Slot, QRectF, QUrl
from PySide6.QtGui import QGuiApplication, QImage

from ..config_form_bindings import effective_device_bindings, power_supply_bindings
from ..config_projection import projected_driver_mode
from ..instrument_card_model import instrument_picture_path
from ..rack_layout import SLOT_COUNT, move_rack_supply, valid_rack_slots


class RackSession(QObject):
    changed = Signal()
    trayChanged = Signal()

    @Property(int, constant=True)
    def dragDistance(self):
        return QGuiApplication.styleHints().startDragDistance()

    #: ``cable.png`` 的不透明内容包围盒（懒加载缓存，见 :meth:`cable_geometry`）。
    _CABLE_SOURCE: tuple[int, int, int, int] | None = None

    def __init__(self, wizard):
        super().__init__(wizard)
        self.wizard = wizard
        self._bindings = {}
        self._supplies = ()
        self._slots = {}
        self._selected = ""
        self._tray = []
        self._driver = False
        self._display_addresses = {}

    @staticmethod
    def project(config, slots=None, *, supply_ids=None):
        bindings = effective_device_bindings(config)
        supplies = tuple(power_supply_bindings(bindings) if supply_ids is None else supply_ids)
        return bindings, supplies, valid_rack_slots(slots, supplies), projected_driver_mode(config)

    def apply_projection(self, projection):
        self._bindings, self._supplies, self._slots, self._driver = projection
        self._display_addresses = {}
        self._selected = ""
        self._sync()

    def load(self, config, slots=None):
        self.apply_projection(self.project(config, slots))

    def set_discovered_addresses(self, cards):
        self._display_addresses = {
            card["role"]: (card["label"], card["address"])
            for card in cards if card["role"] != "power_supply"
        }
        self.changed.emit()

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
        #: ``cable.png`` 按不透明内容裁出来的矩形（Widgets 贴图用的就是这一块）。
        source = self.cable_geometry()
        return {
            "selected": self._selected, "driver": self._driver,
            "editable": not self.wizard.write_block_reason(),
            "slots": [occupants.get(index, "") for index in range(SLOT_COUNT)],
            "source": self._label("signal_generator"),
            "analyzer": self._label("spectrum_analyzer"),
            "placed": len(self._slots), "total": len(self._supplies),
            "ready": len(self._slots) == len(self._supplies),
            # 示意图两端的仪器卡片与射频线：与 Widgets 的 ``_paint_side_cards`` /
            # ``_paint_cable`` 读同一份资产，QML 页因此能画出同样的画面。
            "signalPicture": self._picture("signal_generator"),
            "spectrumPicture": self._picture("spectrum_analyzer"),
            "sourceModel": self._field("signal_generator", "model"),
            "sourceRole": "信号发生器",
            "sourceAddress": self._display_address("signal_generator"),
            "analyzerModel": self._field("spectrum_analyzer", "model"),
            "analyzerRole": "频谱分析仪",
            "analyzerAddress": self._display_address("spectrum_analyzer"),
            "cablePicture": self._cable_url(),
            #: ``cable.png`` 按不透明内容裁出来的矩形（Widgets 贴图用的就是这一块）。
            "cableSource": {
                "left": source[0], "top": source[1],
                "width": source[2], "height": source[3],
            },
        }

    def _label(self, role):
        binding = self._bindings.get(role, {})
        return binding.get("label") or binding.get("model") or ""

    def _field(self, role, key):
        binding = self._bindings.get(role, {})
        return str(binding.get(key) or "")

    def _display_address(self, role):
        label, address = self._display_addresses.get(role, (None, ""))
        return address if label == self._label(role) else (
            self._field(role, "visa_address") or self._field(role, "last_ip")
        )

    def _picture(self, role):
        binding = self._bindings.get(role, {})
        path = instrument_picture_path(role, binding.get("model"))
        return QUrl.fromLocalFile(str(path)) if path is not None else QUrl()

    @staticmethod
    def _cable_url():
        path = Path(__file__).resolve().parents[3] / "assets" / "cable.png"
        return QUrl.fromLocalFile(str(path))

    @classmethod
    def cable_geometry(cls):
        """返回 ``cable.png`` 的裁切矩形，与 Widgets 的 ``_cable_source`` 同一算法。

        Widgets 把图片按不透明像素的包围盒裁掉透明留白后整张贴；QML 用这份尺寸把
        同一块内容切成三段（见 ``CableSpan.qml``）。图片读不到时退回整张图的矩形。
        """
        if cls._CABLE_SOURCE is None:
            path = Path(__file__).resolve().parents[3] / "assets" / "cable.png"
            image = QImage(str(path))
            if image.isNull():
                cls._CABLE_SOURCE = (0, 0, 289, 172)
            else:
                width, height = image.width(), image.height()
                columns = [x for x in range(width)
                           if any(image.pixelColor(x, y).alpha() > 10 for y in range(height))]
                rows = [y for y in range(height)
                        if any(image.pixelColor(x, y).alpha() > 10 for x in range(width))]
                if columns and rows:
                    left, right = min(columns), max(columns) + 1
                    top, bottom = min(rows), max(rows) + 1
                    cls._CABLE_SOURCE = (left, top, right - left, bottom - top)
                else:
                    cls._CABLE_SOURCE = (0, 0, width, height)
        return cls._CABLE_SOURCE

    @Slot(str)
    def select(self, supply):
        if self.wizard.page == "rack" and not self.wizard.write_block_reason() and supply in self._supplies:
            self._selected = supply
            self.changed.emit()

    @Slot(str, int)
    def place(self, supply, index):
        if (self.wizard.page == "rack" and not self.wizard.write_block_reason()
                and supply in self._supplies and -1 <= index < SLOT_COUNT):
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
            if self.wizard.write_block_reason():
                self.wizard.returnToWelcome()
            else:
                self.wizard.show_page("discovery")
        elif action == "next":
            if self.wizard.write_block_reason():
                self.wizard.show_page("power")
            elif self.state["ready"]:
                self.wizard.accept_rack()
