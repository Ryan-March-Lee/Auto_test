pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    color: theme.canvas
    readonly property bool editable: form.state.editable ?? true

    function instrumentRect(role: string, destination: Item): rect {
        const item = role === "signal_generator" ? signalSource : spectrumAnalyzer;
        return item.mapToItem(destination, Qt.rect(0, 0, item.width, item.height));
    }

    function cardRect(supply: string, destination: Item): rect {
        for (let i = 0; i < trayCards.count; ++i) {
            const card = trayCards.itemAt(i) as SupplyCard;
            if (card && card.supply === supply)
                return card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height));
        }
        const index = form.state.slots.indexOf(supply);
        const slot = index < 0 ? null : slots.itemAt(index);
        return slot ? slot.mapToItem(destination, Qt.rect(5, 5, slot.width - 10, slot.height - 10))
                    : Qt.rect(root.width / 2 - 66, root.height / 2 - 16, 132, 32);
    }

    function dropSupply(supply: string, position: point) {
        const trayPoint = tray.mapFromItem(null, position);
        if (tray.contains(trayPoint)) {
            form.place(supply, -1);
            return;
        }
        for (let i = 0; i < slots.count; ++i) {
            const slot = slots.itemAt(i);
            if (slot && slot.contains(slot.mapFromItem(null, position))) {
                form.place(supply, i);
                return;
            }
        }
    }

    component SupplyCard: MeasurementButton {
        id: card
        required property string supply
        theme: root.theme
        text: supply
        objectName: (slotIndex < 0 ? "tray_" : "slot_") + supply
        enabled: root.editable
        highlighted: root.form.state.selected === supply
        onClicked: {
            const selected = root.form.state.selected;
            if (slotIndex >= 0 && selected && selected !== supply) root.form.placeSelected(slotIndex);
            else root.form.select(supply);
        }
        property int slotIndex: -1
        DragHandler {
            id: drag
            target: null
            enabled: card.enabled && card.visible && root.visible
            onGrabChanged: (transition, point) => {
                if (transition === PointerDevice.UngrabExclusive && enabled)
                    root.dropSupply(card.supply, point.scenePosition);
            }
        }
        z: drag.active ? 1 : 0
        transform: Translate {
            x: drag.active ? drag.activeTranslation.x : 0
            y: drag.active ? drag.activeTranslation.y : 0
        }
    }

    ColumnLayout {
        width: Math.min(1000, root.width - 36)
        x: (root.width - width) / 2
        y: 18
        height: root.height - 36
        spacing: 10
        Label {
            text: "仪器排布"
            Layout.alignment: Qt.AlignHCenter
            font.pixelSize: 26
            font.bold: true
            color: root.theme.text
        }
        RowLayout {
            Layout.alignment: Qt.AlignHCenter
            Label {
                id: signalSource
                objectName: "rackSignalSource"
                text: root.form.state.source || "信号源"
                color: root.theme.text
                textFormat: Text.PlainText
            }
            Label {
                text: root.form.state.driver ? "→  驱动功放  →  主功放  →" : "→  主功放  →"
                color: root.theme.text
            }
            Label {
                id: spectrumAnalyzer
                objectName: "rackSpectrumAnalyzer"
                text: root.form.state.analyzer || "频谱仪"
                color: root.theme.text
                textFormat: Text.PlainText
            }
        }
        WizardGroup {
            Layout.fillWidth: true
            theme: root.theme
            title: "待排布电源"
            contentHeight: tray.implicitHeight
            Item {
                id: tray
                width: parent.width
                readonly property int columns: Math.max(1, Math.floor(width / 140))
                implicitHeight: Math.max(1, Math.ceil(root.form.tray.length / columns)) * 38
                Label {
                    visible: root.form.tray.length === 0
                    text: root.form.state.total > 0 ? "全部电源已放入架位" : "当前没有电源"
                    color: root.theme.text_secondary
                }
                Repeater {
                    id: trayCards
                    model: root.form.tray
                    delegate: SupplyCard {
                        required property int index
                        required property string modelData
                        supply: modelData
                        x: (index % tray.columns) * 140
                        y: Math.floor(index / tray.columns) * 38
                        width: 132
                    }
                }
            }
        }
        Label {
            visible: root.editable
            text: "将电源拖入架位，或选中电源后点击架位。"
            color: root.theme.text_secondary
        }
        GridLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            columns: 3
            Repeater {
                id: slots
                model: 9
                delegate: Rectangle {
                    id: slot
                    required property int index
                    readonly property string supply: root.form.state.slots[index] ?? ""
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumHeight: 46
                    color: root.theme.surface
                    border.color: root.theme.border_strong
                    radius: parseFloat(root.theme.radius_card)
                    MeasurementButton {
                        objectName: "rackSlot" + slot.index
                        anchors.fill: parent
                        anchors.margins: 5
                        theme: root.theme
                        text: "架位 " + (slot.index + 1)
                        visible: slot.supply.length === 0 || root.form.state.selected.length > 0
                        enabled: root.editable
                        onClicked: root.form.placeSelected(slot.index)
                    }
                    SupplyCard {
                        anchors.centerIn: parent
                        supply: slot.supply
                        slotIndex: slot.index
                        visible: supply.length > 0
                    }
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            MeasurementButton {
                objectName: "rackBack"
                theme: root.theme
                text: root.editable ? "上一步" : "返回欢迎页"
                onClicked: root.form.request("back")
            }
            MeasurementButton {
                theme: root.theme
                text: "退回托盘"
                visible: root.editable
                enabled: root.form.state.selected.length > 0
                      && root.form.state.slots.indexOf(root.form.state.selected) >= 0
                onClicked: root.form.placeSelected(-1)
            }
            Item { Layout.fillWidth: true }
            Label {
                text: root.form.state.placed + " / " + root.form.state.total + " 台电源已排布"
                color: root.theme.text_secondary
            }
            MeasurementButton {
                objectName: "rackNext"
                theme: root.theme
                text: "下一步"
                enabled: !root.editable || root.form.state.ready
                highlighted: true
                onClicked: root.form.request("next")
            }
        }
    }
}
