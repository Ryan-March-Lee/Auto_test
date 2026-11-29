pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 配置快照选择器：与 Widgets 的 ConfigurationSnapshotDialog 同一张表。
//
// 每行一条已保存配置：名称（左，可省略）+ 保存时间（右，小字，项目内置模板显式标注）；
// 选中行浅主色底 + 主色描边；双击直接加载。底部“刷新 / 取消 / 加载选中配置”。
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
        spacing: 8
        Label {
            text: qsTr("选择一份已保存的配置，加载后进入测试配置页。")
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            color: root.theme.text
            font.pointSize: root.theme.fontBody
        }
        Label {
            text: root.form.message
            visible: text.length > 0
            color: root.theme.text_secondary
            font.pointSize: root.theme.fontSmall
        }
        ListView {
            id: list
            Layout.fillHeight: true
            Layout.fillWidth: true
            model: root.form.entries
            clip: true
            spacing: 4
            ScrollBar.vertical: ScrollBar { }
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
                        font.pointSize: root.theme.fontBody
                    }
                    Label {
                        text: entry.modelData.savedAt
                        color: root.theme.text_secondary
                        textFormat: Text.PlainText
                        font.pointSize: root.theme.fontSmall
                    }
                }
                background: Rectangle {
                    radius: root.theme.radiusControl
                    color: entry.highlighted || entry.hovered
                        ? root.theme.primary_soft : root.theme.surface
                    border.width: 1
                    border.color: entry.highlighted || entry.visualFocus
                        ? root.theme.primary : root.theme.border
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            MeasurementButton {
                objectName: "snapshotRefresh"
                theme: root.theme
                text: qsTr("刷新")
                onClicked: root.form.refresh()
            }
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "snapshotCancel"
                theme: root.theme
                text: qsTr("取消")
                onClicked: root.form.cancel()
            }
            MeasurementButton {
                objectName: "snapshotLoad"
                theme: root.theme
                text: qsTr("加载选中配置")
                enabled: root.selectedKey.length > 0
                highlighted: true
                onClicked: root.form.choose(root.selectedKey)
            }
        }
    }
}
