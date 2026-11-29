pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.canvas

    readonly property int occupiedCount: root.form.supplies.length
    readonly property int minRow: root._minSlotRow()
    readonly property int maxRow: root._maxSlotRow()
    readonly property int minColumn: root._minSlotColumn()
    readonly property int maxColumn: root._maxSlotColumn()
    readonly property int columns: Math.max(1, maxColumn - minColumn + 1)
    readonly property int rows: Math.max(1, maxRow - minRow + 1)
    readonly property real cardScale: Math.min(1,
        Math.max(0.35, (Math.min(theme.contentWidth, width - 48)
            - (columns - 1) * 22) / (columns * 440)))

    function _slotFor(supply, fallback) {
        const slot = root.form.devices[supply]?.slot;
        return typeof slot === "number" && slot > 0 ? slot - 1 : fallback;
    }
    function _minSlotRow() {
        let value = 2;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.min(value, Math.floor(root._slotFor(root.form.supplies[i], i) / 3));
        return root.form.supplies.length ? value : 0;
    }
    function _maxSlotRow() {
        let value = 0;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.max(value, Math.floor(root._slotFor(root.form.supplies[i], i) / 3));
        return value;
    }
    function _minSlotColumn() {
        let value = 2;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.min(value, root._slotFor(root.form.supplies[i], i) % 3);
        return root.form.supplies.length ? value : 0;
    }
    function _maxSlotColumn() {
        let value = 0;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.max(value, root._slotFor(root.form.supplies[i], i) % 3);
        return value;
    }
    function cardRect(supply: string, destination: Item): rect {
        const card = supplyCards.itemAt(root.form.supplies.indexOf(supply));
        return card ? card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height))
                    : Qt.rect(root.width / 2 - 100, root.height / 2 - 50, 200, 100);
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24
        anchors.rightMargin: 24
        anchors.topMargin: 12
        anchors.bottomMargin: 16
        spacing: 10

        Label {
            text: "电源配置"
            Layout.alignment: Qt.AlignHCenter
            font.pixelSize: 28
            font.bold: true
            color: root.theme.text
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.readOnly
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.warning
            textFormat: Text.PlainText
        }
        ScrollView {
            id: scroller
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            Item {
                id: cardWall
                width: Math.min(root.theme.contentWidth, scroller.availableWidth)
                x: (scroller.availableWidth - width) / 2
                height: root.rows * (186 * root.cardScale) + (root.rows - 1) * 22 + 16

                Repeater {
                    id: supplyCards
                    model: root.form.supplies
                    delegate: Item {
                        id: wrapper
                        required property int index
                        required property string modelData
                        readonly property int slot: root._slotFor(modelData, index)
                        readonly property int row: Math.floor(slot / 3) - root.minRow
                        readonly property int column: slot % 3 - root.minColumn
                        readonly property var device: root.form.devices[modelData]
                        width: 440 * root.cardScale
                        height: 186 * root.cardScale
                        x: (cardWall.width - root.columns * width - (root.columns - 1) * 22) / 2
                            + column * (width + 22)
                        y: 8 + row * (height + 22)

                        PowerSupplyCard {
                            anchors.fill: parent
                            theme: root.theme
                            form: root.form
                            supply: wrapper.modelData
                            device: wrapper.device
                            scaleFactor: root.cardScale
                            motionEnabled: root.motionEnabled
                        }
                    }
                }
                Label {
                    anchors.centerIn: parent
                    visible: root.form.supplies.length === 0
                    text: "当前没有绑定电源。"
                    color: root.theme.text_secondary
                }
            }
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.error
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.danger
            textFormat: Text.PlainText
        }
        RowLayout {
            Layout.fillWidth: true
            MeasurementButton {
                objectName: "powerBack"
                theme: root.theme
                text: root.form.state.backText ?? "上一步"
                visible: root.form.state.back
                enabled: root.form.state.navigable
                onClicked: root.form.request("back")
            }
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "powerNext"
                theme: root.theme
                text: "下一步"
                highlighted: true
                enabled: root.form.state.navigable
                onClicked: root.form.request("next")
            }
        }
    }
}
