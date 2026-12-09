pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 历史结果选择弹窗：与 Widgets 的 HistoryResultDialog 同一张表。
//
// 每行一条记录：文件名（左上，可省略）、类型/来源/修改时间（右侧小字）；选中行用主色
// 浅底与主色描边，鼠标悬停转浅底；底部三个动作（刷新 / 取消 / 加载选中结果），主操作
// 在最右。
ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property bool grouped: false
    spacing: 8

    Label {
        Layout.fillWidth: true
        text: qsTr("选择一条已归档的历史结果，加载到数据可视化页查看。")
        wrapMode: Text.Wrap
        font.pointSize: root.theme.fontBody
        color: root.theme.text
    }
    ListView {
        id: results
        objectName: "historyResults"
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        spacing: 4
        model: root.adapter.rows
        ScrollBar.vertical: ScrollBar { }
        delegate: ColumnLayout {
            id: rowDelegate
            required property int index
            required property var modelData
            width: results.width
            spacing: 0
            Label {
                Layout.fillWidth: true
                visible: root.grouped && text.length > 0
                text: rowDelegate.modelData.group ?? ""
                textFormat: Text.PlainText
                font.bold: true
                font.pointSize: root.theme.fontSmall
                color: root.theme.text_secondary
            }
            ItemDelegate {
                id: resultButton
                objectName: "historyRow" + rowDelegate.index
                Layout.fillWidth: true
                Layout.preferredHeight: 56
                enabled: !root.adapter.busy
                highlighted: rowDelegate.index === root.adapter.selectedIndex
                onClicked: root.adapter.select(rowDelegate.index)
                onDoubleClicked: {
                    root.adapter.select(rowDelegate.index);
                    root.adapter.loadSelected();
                }
                contentItem: ColumnLayout {
                    spacing: 2
                    Label {
                        Layout.fillWidth: true
                        text: rowDelegate.modelData.filename
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.pointSize: root.theme.fontBody
                        color: resultButton.highlighted ? root.theme.primary_pressed : root.theme.text
                    }
                    Label {
                        Layout.fillWidth: true
                        text: rowDelegate.modelData.kind + qsTr("    ") + rowDelegate.modelData.source
                            + qsTr("    ") + rowDelegate.modelData.modified
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.pointSize: root.theme.fontSmall
                        color: root.theme.text_secondary
                    }
                }
                background: Rectangle {
                    radius: root.theme.radiusControl
                    color: resultButton.highlighted || resultButton.hovered
                        ? root.theme.primary_soft : root.theme.surface
                    border.width: 1
                    border.color: resultButton.highlighted || resultButton.visualFocus
                        ? root.theme.primary : root.theme.border
                }
            }
        }
    }
    Label {
        Layout.fillWidth: true
        visible: root.adapter.empty && !root.adapter.busy && !pickerError.visible
        text: root.adapter.emptyText
        color: root.theme.text_muted
        font.pointSize: root.theme.fontBody
        wrapMode: Text.Wrap
    }
    Label {
        objectName: "historyBusy"
        Layout.fillWidth: true
        visible: root.adapter.busy
        text: qsTr("正在处理历史结果，请稍候…")
        textFormat: Text.PlainText
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontBody
        wrapMode: Text.Wrap
    }
    Label {
        id: pickerError
        objectName: "historyPickerError"
        Layout.fillWidth: true
        text: root.adapter.errorText ?? ""
        visible: text.length > 0
        textFormat: Text.PlainText
        wrapMode: Text.WrapAnywhere
        color: root.theme.danger
        font.pointSize: root.theme.fontBody
    }
    RowLayout {
        Layout.fillWidth: true
        spacing: 10
        Item { Layout.fillWidth: true }
        MeasurementButton {
            objectName: "historyRefresh"
            theme: root.theme
            text: qsTr("刷新")
            enabled: !root.adapter.busy
            onClicked: root.adapter.refresh()
        }
        MeasurementButton {
            objectName: "historyCancel"
            theme: root.theme
            text: qsTr("取消")
            onClicked: root.adapter.cancel()
        }
        MeasurementButton {
            objectName: "historyLoad"
            theme: root.theme
            text: qsTr("加载选中结果")
            highlighted: true
            enabled: root.adapter.hasSelection && !root.adapter.busy
            onClicked: root.adapter.loadSelected()
        }
    }
}
