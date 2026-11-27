pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    property string selectedKey: ""
    color: theme.canvas
    Connections {
        target: root.form
        function onChanged() { root.selectedKey = ""; }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 14
        Label {
            text: "选择一份已保存的配置，加载后进入测试配置页。"
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            color: root.theme.text
        }
        Label {
            text: root.form.message
            visible: text.length > 0
            color: root.theme.text_secondary
        }
        ListView {
            id: list
            Layout.fillHeight: true
            Layout.fillWidth: true
            model: root.form.entries
            clip: true
            spacing: 4
            ScrollBar.vertical: ScrollBar {}
            delegate: ItemDelegate {
                id: entry
                required property var modelData
                required property int index
                objectName: "snapshotRow" + index
                width: list.width - 8
                highlighted: root.selectedKey === modelData.key
                Accessible.name: modelData.name
                onClicked: root.selectedKey = modelData.key
                onDoubleClicked: root.form.choose(modelData.key)
                Keys.onReturnPressed: root.form.choose(modelData.key)
                contentItem: RowLayout {
                    Label {
                        Layout.fillWidth: true
                        text: entry.modelData.name
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        color: root.theme.text
                    }
                    Label { text: entry.modelData.savedAt; color: root.theme.text_secondary; textFormat: Text.PlainText }
                }
                background: Rectangle {
                    color: entry.highlighted || entry.hovered ? root.theme.primary_soft : root.theme.surface
                    border.color: entry.highlighted || entry.visualFocus ? root.theme.primary : root.theme.border
                    radius: parseFloat(root.theme.radius_control)
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            MeasurementButton { theme: root.theme; text: "刷新"; onClicked: root.form.refresh() }
            Item { Layout.fillWidth: true }
            MeasurementButton { objectName: "snapshotCancel"; theme: root.theme; text: "取消"; onClicked: root.form.cancel() }
            MeasurementButton {
                objectName: "snapshotLoad"
                theme: root.theme
                text: "加载选中配置"
                enabled: root.selectedKey.length > 0
                highlighted: true
                onClicked: root.form.choose(root.selectedKey)
            }
        }
    }
}
