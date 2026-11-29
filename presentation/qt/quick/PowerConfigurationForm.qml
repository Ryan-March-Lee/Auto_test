pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 电源配置页：与 Widgets 入口 ``power_configuration_page`` 同一版式与卡片资产。
//
// 版心宽 ``theme.contentWidth``、左右 24 / 上 12 / 下 16 的页边距，页首只有居中大标题
// （pageTitle 28pt）；卡片墙按九宫格（每行 3 张）居中排布电源通道卡片，卡片尺寸 440×186、
// 间距 22（与 ``power_card_wall._CARD_GAP`` 一致），整体按可用宽度等比收窄。
Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.canvas

    //: 与 power_card.py 的 POWER_CARD_WIDTH / POWER_CARD_HEIGHT、power_card_wall._CARD_GAP 一致。
    readonly property int cardWidth: 440
    readonly property int cardHeight: 186
    readonly property int cardGap: 22
    readonly property int cardColumns: 3

    readonly property int occupiedCount: root.form.supplies.length
    readonly property int minRow: root._minSlotRow()
    readonly property int maxRow: root._maxSlotRow()
    readonly property int minColumn: root._minSlotColumn()
    readonly property int maxColumn: root._maxSlotColumn()
    readonly property int columns: Math.max(1, maxColumn - minColumn + 1)
    readonly property int rows: Math.max(1, maxRow - minRow + 1)
    readonly property real cardScale: Math.min(1,
        Math.max(0.35, (Math.min(theme.contentWidth, width - 48)
            - (columns - 1) * cardGap) / (columns * cardWidth)))

    function _slotFor(supply, fallback) {
        const slot = root.form.devices[supply]?.slot;
        return typeof slot === "number" && slot > 0 ? slot - 1 : fallback;
    }
    function _minSlotRow() {
        let value = root.cardColumns - 1;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.min(value, Math.floor(root._slotFor(root.form.supplies[i], i) / root.cardColumns));
        return root.form.supplies.length ? value : 0;
    }
    function _maxSlotRow() {
        let value = 0;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.max(value, Math.floor(root._slotFor(root.form.supplies[i], i) / root.cardColumns));
        return value;
    }
    function _minSlotColumn() {
        let value = root.cardColumns - 1;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.min(value, root._slotFor(root.form.supplies[i], i) % root.cardColumns);
        return root.form.supplies.length ? value : 0;
    }
    function _maxSlotColumn() {
        let value = 0;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.max(value, root._slotFor(root.form.supplies[i], i) % root.cardColumns);
        return value;
    }
    function cardRect(supply, destination) {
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
            text: qsTr("电源配置")
            Layout.alignment: Qt.AlignHCenter
            font.pointSize: root.theme.fontPageTitle
            font.weight: Font.Bold
            color: root.theme.text
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.readOnly
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.warning
            font.pointSize: root.theme.fontSmall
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
                height: root.rows * (root.cardHeight * root.cardScale)
                    + (root.rows - 1) * root.cardGap + 16

                Repeater {
                    id: supplyCards
                    model: root.form.supplies
                    delegate: Item {
                        id: wrapper
                        required property int index
                        required property string modelData
                        readonly property int slot: root._slotFor(modelData, index)
                        readonly property int row: Math.floor(slot / root.cardColumns) - root.minRow
                        readonly property int column: slot % root.cardColumns - root.minColumn
                        readonly property var device: root.form.devices[modelData]
                        width: root.cardWidth * root.cardScale
                        height: root.cardHeight * root.cardScale
                        x: (cardWall.width - root.columns * width - (root.columns - 1) * root.cardGap) / 2
                            + column * (width + root.cardGap)
                        y: 8 + row * (height + root.cardGap)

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
                    text: qsTr("当前没有绑定电源。")
                    color: root.theme.text_secondary
                    font.pointSize: root.theme.fontBody
                }
            }
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.error
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.danger
            font.pointSize: root.theme.fontSmall
            textFormat: Text.PlainText
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            MeasurementButton {
                objectName: "powerBack"
                theme: root.theme
                text: root.form.state.backText ?? qsTr("上一步")
                visible: root.form.state.back
                enabled: root.form.state.navigable
                onClicked: root.form.request("back")
            }
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "powerNext"
                theme: root.theme
                text: qsTr("下一步")
                highlighted: true
                enabled: root.form.state.navigable
                onClicked: root.form.request("next")
            }
        }
    }
}
