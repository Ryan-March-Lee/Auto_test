pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: false
    color: theme.canvas

    function cardRect(key: string, destination: Item): rect {
        pageLayout.ensurePolished();
        list.forceLayout();
        for (let i = 0; i < list.count; ++i) {
            const card = list.itemAtIndex(i) as DiscoveryCard;
            if (card && card.key === key)
                return card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height));
        }
        return Qt.rect(root.width / 2 - 43, root.height / 2 - 58, 86, 116);
    }

    ColumnLayout {
        id: pageLayout
        width: Math.max(0, Math.min(root.theme.contentWidth, root.width - 36))
        x: (root.width - width) / 2
        y: 18
        height: root.height - 36
        spacing: 12

        Label {
            text: "仪表配置"
            Layout.alignment: Qt.AlignHCenter
            font.pixelSize: 26
            font.bold: true
            color: root.theme.text
        }
        RowLayout {
            Layout.fillWidth: true
            WizardField {
                theme: root.theme
                objectName: "scanSubnet"
                label: "扫描网段"
                Layout.fillWidth: true
                enabled: root.form.state.ready && !root.form.state.scanning
                text: root.form.state.subnet
                onEdited: value => root.form.editSubnet(value)
            }
            ColumnLayout {
                Label { text: "扫描方式"; color: root.theme.text_secondary }
                ComboBox {
                    Accessible.name: "扫描方式"
                    enabled: root.form.state.ready && !root.form.state.scanning
                    model: root.form.modes
                    currentIndex: root.form.state.mode
                    onActivated: index => root.form.chooseMode(index)
                }
            }
            MeasurementButton {
                objectName: "discoveryScan"
                theme: root.theme
                Layout.alignment: Qt.AlignBottom
                text: root.form.state.scanning ? "停止扫描" : "查找设备"
                highlighted: !root.form.state.scanning
                enabled: root.form.state.scanning || root.form.state.ready
                onClicked: root.form.request(root.form.state.scanning ? "stop" : "scan")
            }
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.hint
            wrapMode: Text.Wrap
            color: root.theme.text_secondary
            textFormat: Text.PlainText
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.status
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.text
            textFormat: Text.PlainText
        }
        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: root.form.state.scanning
            Item {
                id: deck
                objectName: "discoveryWaitDeck"
                anchors.centerIn: parent
                width: 86
                height: 116
                property real spread: 0
                SequentialAnimation on spread {
                    running: deck.visible && root.motionEnabled
                    loops: Animation.Infinite
                    NumberAnimation { to: 1; duration: 430; easing.type: Easing.InOutCubic }
                    NumberAnimation { to: 0; duration: 430; easing.type: Easing.InOutCubic }
                    onStopped: deck.spread = 0
                }
                Repeater {
                    model: 7
                    delegate: Rectangle {
                        required property int index
                        anchors.fill: parent
                        transformOrigin: Item.Bottom
                        rotation: (index - 3) * (2 + 9 * deck.spread)
                        radius: 6
                        border.color: root.theme.primary
                        color: index % 2 === 0 ? root.theme.primary_soft : root.theme.surface
                    }
                }
            }
        }
        ListView {
            id: list
            objectName: "discoveryDevices"
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: !root.form.state.scanning
            model: root.form
            spacing: 6
            clip: true
            ScrollBar.vertical: ScrollBar {}
            delegate: DiscoveryCard { width: list.width - 12 }
        }
        component DiscoveryCard: CheckDelegate {
                id: card
                required property string key
                required property string code
                required property string description
                required property string address
                required property string status
                required property string detail
                required property url picture
                required property bool selectable
                required property bool selected
                checked: selected
                checkable: selectable && (root.form.state.editable ?? true)
                objectName: "discovered_" + key
                hoverEnabled: true
                padding: 10
                Accessible.name: [code, description, status].filter(Boolean).join(" · ")
                onToggled: root.form.select(key, checked)
                ToolTip.visible: hovered && detail.length > 0
                ToolTip.text: detail
                background: Rectangle {
                    color: card.checked || card.hovered ? root.theme.primary_soft : root.theme.surface
                    radius: parseFloat(root.theme.radius_card)
                    border.color: card.activeFocus || card.checked ? root.theme.primary : root.theme.border
                }
                contentItem: Item {
                    // Compute height at the delegate's actual width before ListView positions it.
                    implicitHeight: Math.max(pictureFrame.visible ? pictureFrame.height : 0,
                                             codeLabel.implicitHeight + detailsLabel.implicitHeight)
                    Image {
                        id: pictureFrame
                        source: card.picture
                        visible: status === Image.Ready
                        width: 90
                        height: 48
                        anchors.verticalCenter: parent.verticalCenter
                        fillMode: Image.PreserveAspectFit
                    }
                    Column {
                        x: pictureFrame.visible ? pictureFrame.width + 5 : 0
                        width: Math.max(0, card.availableWidth - x - 36)
                        anchors.verticalCenter: parent.verticalCenter
                        Label { id: codeLabel; text: card.code; font.bold: true; textFormat: Text.PlainText }
                        Label {
                            id: detailsLabel
                            text: [card.description, card.address, card.status].filter(Boolean).join(" · ")
                            width: parent.width
                            wrapMode: Text.Wrap
                            color: root.theme.text_secondary
                            textFormat: Text.PlainText
                        }
                    }
                }
        }
        RowLayout {
            Layout.fillWidth: true
            MeasurementButton {
                objectName: "discoveryWelcome"
                theme: root.theme
                text: "返回欢迎页"
                onClicked: root.form.request("welcome")
            }
            MeasurementButton {
                theme: root.theme
                text: "清除结果"
                visible: root.form.state.hasResults
                onClicked: root.form.request("clear")
            }
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "discoverySelectAll"
                theme: root.theme
                text: "全选"
                visible: root.form.state.selectable
                enabled: (root.form.state.editable ?? true) && !root.form.state.allSelected
                onClicked: root.form.request("all")
            }
            MeasurementButton {
                objectName: "discoveryApply"
                theme: root.theme
                text: "应用设备并继续"
                visible: root.form.state.selectable
                enabled: (root.form.state.editable ?? true) && root.form.state.selected
                highlighted: true
                onClicked: root.form.request("apply")
            }
        }
    }
}
