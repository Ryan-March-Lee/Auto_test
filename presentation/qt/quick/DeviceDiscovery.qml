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
    readonly property int cardWidth: 190
    readonly property int cardHeight: 252
    readonly property int contentWidth: Math.min(theme.contentWidth, width - 32)
    readonly property int columnCount: Math.max(1, Math.min(6,
        Math.floor((contentWidth - 16) / (cardWidth + 10))))
    readonly property real cardScale: Math.min(1,
        Math.max(160, (contentWidth - 10 * (columnCount - 1)) / columnCount) / cardWidth)
    readonly property int cardGap: 10
    readonly property int rowHeight: Math.round(cardHeight * cardScale)

    function cardRect(key: string, destination: Item): rect {
        for (let i = 0; i < cardRepeater.count; ++i) {
            const card = cardRepeater.itemAt(i);
            if (card && card.objectName === "discovered_" + key)
                return card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height));
        }
        return Qt.rect(root.width / 2 - cardWidth / 2, root.height / 2 - cardHeight / 2,
                       cardWidth, cardHeight);
    }

    ColumnLayout {
        id: pageLayout
        width: root.contentWidth
        x: (root.width - width) / 2
        y: 8
        height: root.height - 16
        spacing: 0

        Label {
            Layout.alignment: Qt.AlignHCenter
            text: "仪表配置"
            font.pixelSize: 28
            font.bold: true
            color: root.theme.text
        }
        Item { Layout.preferredHeight: 24 }
        RowLayout {
            Layout.alignment: Qt.AlignHCenter
            spacing: 8
            Label { text: "扫描网段:"; color: root.theme.text; font.pixelSize: 15; font.weight: Font.DemiBold }
            TextField {
                objectName: "scanSubnetInput"
                Layout.preferredWidth: 200
                text: root.form.state.subnet
                enabled: root.form.state.ready && !root.form.state.scanning
                selectByMouse: true
                onTextEdited: root.form.editSubnet(text)
                background: Rectangle {
                    radius: parseFloat(root.theme.radius_control)
                    color: "white"
                    border.color: parent.activeFocus ? root.theme.primary : root.theme.border_strong
                }
            }
            Item { Layout.preferredWidth: 8 }
            Label { text: "扫描方式:"; color: root.theme.text; font.pixelSize: 15; font.weight: Font.DemiBold }
            ComboBox {
                objectName: "scanMode"
                Layout.preferredWidth: 190
                model: root.form.modes
                currentIndex: root.form.state.mode
                enabled: root.form.state.ready && !root.form.state.scanning
                onActivated: index => root.form.chooseMode(index)
            }
        }
        Item { Layout.preferredHeight: 18 }
        Label {
            Layout.alignment: Qt.AlignHCenter
            Layout.maximumWidth: parent.width
            text: root.form.state.hint
            wrapMode: Text.Wrap
            horizontalAlignment: Text.AlignHCenter
            color: root.form.state.mode === 0 ? root.theme.warning : root.theme.text_secondary
            textFormat: Text.PlainText
        }
        Item { Layout.preferredHeight: 34 }

        Flickable {
            id: resultsSurface
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: width
            contentHeight: root.form.state.hasResults
                ? Math.max(height, cardGrid.height) : height
            interactive: root.form.state.hasResults && cardGrid.height > height
            boundsBehavior: Flickable.StopAtBounds
            clip: true
            ScrollBar.vertical: ScrollBar { }

            Item {
                id: cardGrid
                objectName: "discoveryDevices"
                width: parent.width
                height: (root.rowHeight + root.cardGap)
                    * Math.max(1, Math.ceil(cardRepeater.count / root.columnCount))
                anchors.top: parent.top

                Repeater {
                    id: cardRepeater
                    model: root.form
                    delegate: Item {
                        id: cardWrapper
                        required property int index
                        required property string key
                        required property string code
                        required property string description
                        required property string address
                        required property string status
                        required property string detail
                        required property url picture
                        required property bool selectable
                        required property bool selected
                        objectName: "discovered_" + key
                        readonly property int row: Math.floor(index / root.columnCount)
                        readonly property int column: index % root.columnCount
                        readonly property int itemsInRow: Math.min(root.columnCount,
                            cardRepeater.count - row * root.columnCount)
                        readonly property real rowWidth: itemsInRow * root.cardWidth * root.cardScale
                            + (itemsInRow - 1) * root.cardGap
                        readonly property real rowLeft: (cardGrid.width - rowWidth) / 2
                        readonly property real finalX: rowLeft + column * (root.cardWidth * root.cardScale + root.cardGap)
                        readonly property real finalY: row * (root.rowHeight + root.cardGap)
                        width: root.cardWidth * root.cardScale
                        height: root.rowHeight
                        x: finalX
                        y: finalY
                        opacity: root.form.state.scanning ? 0 : 1
                        Behavior on opacity { enabled: root.motionEnabled; NumberAnimation { duration: 240 } }

                        InstrumentCard {
                            anchors.fill: parent
                            theme: root.theme
                            cardScale: root.cardScale
                            code: cardWrapper.code
                            model: cardWrapper.description.split(" · ")[0] ?? ""
                            role: cardWrapper.description.split(" · ").slice(1).join(" · ")
                            address: cardWrapper.address
                            status: cardWrapper.status
                            detail: cardWrapper.detail
                            picture: cardWrapper.picture
                            selected: cardWrapper.selected
                            selectable: cardWrapper.selectable
                            enabled: root.form.state.editable && !root.form.state.scanning
                            mutedPicture: cardWrapper.selectable && !cardWrapper.selected
                            onActivated: root.form.select(cardWrapper.key, !cardWrapper.selected)
                        }
                    }
                }
            }

            ScanPromptCard {
                id: scanCard
                objectName: root.form.state.scanning ? "discoveryScanStart" : "discoveryScan"
                theme: root.theme
                motionEnabled: root.motionEnabled
                anchors.horizontalCenter: parent.horizontalCenter
                y: Math.max(0, (parent.height - height) / 2)
                visible: !root.form.state.scanning && !root.form.state.hasResults
                onClicked: root.form.request("scan")
            }
            Item {
                id: waitDeck
                objectName: "discoveryWaitDeck"
                width: 420
                height: 340
                anchors.horizontalCenter: parent.horizontalCenter
                y: scanCard.y + scanCard.height / 2 - height / 2
                visible: root.form.state.scanning
                property real spread: 0
                SequentialAnimation on spread {
                    running: waitDeck.visible && root.motionEnabled
                    loops: Animation.Infinite
                    NumberAnimation { to: 1; duration: 520; easing.type: Easing.InOutCubic }
                    PauseAnimation { duration: 720 }
                    NumberAnimation { to: 0; duration: 520; easing.type: Easing.InOutCubic }
                    PauseAnimation { duration: 380 }
                    onStopped: waitDeck.spread = 0
                }
                Repeater {
                    model: 7
                    delegate: Rectangle {
                        required property int index
                        width: 190
                        height: 252
                        x: (parent.width - width) / 2 + (index - 3) * 28 * waitDeck.spread
                        y: (parent.height - height) / 2 + Math.abs(index - 3) * 5 * waitDeck.spread
                        transformOrigin: Item.Bottom
                        rotation: (index - 3) * 5.2 * waitDeck.spread
                        radius: parseFloat(root.theme.radius_card)
                        border.color: index === 6 ? "#1F8B75" : "#526070"
                        color: index === 6 ? "#101827" : (index % 2 ? "#F6FAFF" : "#E9F1FB")
                        opacity: 1 - index * 0.06
                        z: index
                    }
                }
            }
            MeasurementButton {
                objectName: root.form.state.scanning ? "discoveryScan" : "discoveryScanStop"
                theme: root.theme
                text: "停止扫描"
                visible: root.form.state.scanning
                anchors.horizontalCenter: parent.horizontalCenter
                y: Math.min(parent.height - height,
                            waitDeck.y + waitDeck.height + 8)
                onClicked: root.form.request("stop")
            }
            Label {
                anchors.horizontalCenter: parent.horizontalCenter
                y: waitDeck.y + waitDeck.height + 4
                visible: root.form.state.scanning || root.form.state.status.length > 0
                text: root.form.state.scanning
                    ? (root.form.state.status.length > 0 ? root.form.state.status : "正在查找设备 …")
                    : root.form.state.status
                color: root.theme.text_secondary
                wrapMode: Text.Wrap
                horizontalAlignment: Text.AlignHCenter
                width: Math.min(parent.width, 760)
                textFormat: Text.PlainText
            }
        }

        Item {
            id: actionBar
            Layout.fillWidth: true
            Layout.topMargin: 10
            Layout.preferredHeight: 42
            MeasurementButton {
                objectName: "discoveryWelcome"
                theme: root.theme
                text: "返回欢迎页"
                anchors.left: parent.left
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("welcome")
            }
            MeasurementButton {
                id: selectAllButton
                objectName: "discoverySelectAll"
                theme: root.theme
                text: "全选"
                visible: root.form.state.selectable
                enabled: root.form.state.editable && !root.form.state.allSelected
                x: (parent.width - (width + 10 + applyButton.width)) / 2
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("all")
            }
            MeasurementButton {
                id: applyButton
                objectName: "discoveryApply"
                theme: root.theme
                text: "应用设备并继续"
                visible: root.form.state.selectable
                enabled: root.form.state.editable && root.form.state.selected
                x: selectAllButton.x + selectAllButton.width + 10
                anchors.verticalCenter: parent.verticalCenter
                highlighted: true
                onClicked: root.form.request("apply")
            }
            MeasurementButton {
                objectName: "discoveryClear"
                theme: root.theme
                text: "清除结果"
                visible: root.form.state.hasResults
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("clear")
            }
        }
    }
}
