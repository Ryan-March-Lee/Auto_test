"""Discovery controls and a model keyed by scan generation and device identity."""

from PySide6.QtCore import QAbstractListModel, QModelIndex, Property, Qt, QUrl, Signal, Slot

from ..discovery_model import SCAN_MODE_CHOICES


class DeviceListModel(QAbstractListModel):
    changed = Signal()
    _roles = (
        "key", "code", "description", "address", "status", "detail", "picture",
        "selectable", "selected",
    )

    def __init__(self, parent):
        super().__init__(parent)
        self._rows = []

    def roleNames(self):
        return {Qt.ItemDataRole.UserRole + i: name.encode() for i, name in enumerate(self._roles)}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index, role):
        offset = role - Qt.ItemDataRole.UserRole
        if index.isValid() and 0 <= index.row() < len(self._rows) and 0 <= offset < len(self._roles):
            return self._rows[index.row()][offset]
        return None

    def replace_rows(self, rows):
        if [row[0] for row in rows] != [row[0] for row in self._rows]:
            self.beginResetModel()
            self._rows = rows
            self.endResetModel()
        else:
            for index, (old, new) in enumerate(zip(self._rows, rows)):
                if old != new:
                    self._rows[index] = new
                    item = self.index(index, 0)
                    self.dataChanged.emit(item, item)
        self.changed.emit()

    @Property("QStringList", constant=True)
    def modes(self):
        return [label for _mode, label in SCAN_MODE_CHOICES]

    @Property("QVariantMap", notify=changed)
    def state(self):
        return self.discovery_state()


class DiscoveryBinding(DeviceListModel):
    def __init__(self, page, parent):
        super().__init__(parent)
        self._page = page
        self._panel = panel = page.discovery_panel
        panel.presentation_changed.connect(self.refresh)
        panel.phase_changed.connect(self.refresh)
        panel.selection_changed.connect(self.refresh)
        panel.subnet_edit.textChanged.connect(self._notify_changed)
        panel.mode_combo.currentIndexChanged.connect(self._notify_changed)
        self.refresh()

    def _notify_changed(self, *_args):
        self.changed.emit()

    @Slot()
    def refresh(self):
        panel = self._panel
        rows = []
        for card in panel.cards():
            data, device = card.data, card.tag
            identity = device.identity.device_key if device.identity is not None else ""
            key = f"{panel._scan_token}:{identity}:{device.ip}:{device.port}"
            picture = QUrl.fromLocalFile(str(data.picture_path)) if data.picture_path else QUrl()
            rows.append((key, data.code or data.heading, " · ".join(filter(None, (data.model, data.role))),
                         data.address, data.status, data.tooltip, picture, data.checkable, card.is_checked()))
        self.replace_rows(rows)

    def discovery_state(self):
        panel = self._panel
        # 等待牌堆是否还在播放（扫描中或结果挂起）由面板按自己的流程状态回答：
        # Quick 不回读阶段枚举，也就不再把 Widgets 面板模块拉进独立路径的导入闭包。
        scanning = panel.is_waiting()
        selectable = panel.is_interactive() and panel.has_selectable_devices()
        return {
            "subnet": panel.subnet_edit.text(), "mode": panel.mode_combo.currentIndex(),
            "hint": panel.mode_hint.text(), "status": panel.status_label.text(),
            "scanning": scanning, "editable": True,
            "ready": panel.worker is None and not panel._closed,
            "selectable": selectable, "allSelected": panel.all_selectable_selected(),
            "selected": panel.has_selected_devices(), "hasResults": bool(self._rows),
        }

    @Property("QVariantList", notify=DeviceListModel.changed)
    def dealCards(self):
        """发牌画面要用的卡片事实：与卡片委托读同一组行。"""
        cards = []
        for row in self._rows:
            key, code, description, address, status, detail, picture, selectable, selected = row
            model, _, role = description.partition(" · ")
            cards.append({
                "key": key, "code": code, "model": model, "role": role,
                "address": address, "status": status, "detail": detail,
                "picture": picture, "selected": selected, "selectable": selectable,
            })
        return cards

    @Slot(str)
    def editSubnet(self, text):
        if self._page.isVisible() and self._panel.worker is None:
            self._panel.subnet_edit.setText(text)

    @Slot(int)
    def chooseMode(self, index):
        if self._page.isVisible() and self._panel.worker is None and 0 <= index < len(SCAN_MODE_CHOICES):
            self._panel.mode_combo.setCurrentIndex(index)

    @Slot(str, bool)
    def select(self, key, checked):
        if not self._page.isVisible() or not self._panel.is_interactive():
            return
        for row, card in zip(self._rows, self._panel.cards()):
            if row[0] == key and card.checkable:
                card.set_checked(checked, emit=False)
                self._panel.selection_changed.emit()
                return

    @Slot(str)
    def request(self, action):
        if not self._page.isVisible():
            return
        if action == "scan" and self._panel.worker is None:
            self._panel.request_scan()
        elif action == "stop":
            self._panel.cancel_scan()
        elif action == "clear":
            self._panel.clear_results()
        elif action == "all" and self._panel.is_interactive():
            self._page.request_select_all()
        elif action == "apply":
            self._page.request_next()
        elif action == "welcome":
            self._page.return_welcome_requested.emit()
