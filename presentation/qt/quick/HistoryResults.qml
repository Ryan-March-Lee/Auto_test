pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 历史结果选择弹窗：列出已归档结果的同一张表。
//
// 每行一条记录：文件名（左上，可省略）与类型/来源/修改时间（右侧小字）；选中行用主色
// 浅底与主色描边，悬停转浅底。底部三个动作里只有「加载选中结果」是主操作。

ColumnLayout {
    id: root
    required property var adapter
    required property var ds
    property bool grouped: false
    spacing: root.ds.space3

    Label {
        Layout.fillWidth: true
        text: qsTr("选择一条已归档的历史结果，加载到数据可视化页查看。")
        wrapMode: Text.Wrap
        font.pointSize: root.ds.fontBody
        color: root.ds.text
    }
    ListView {
        id: results
        objectName: "historyResults"
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        spacing: root.ds.space1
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
                font.pointSize: root.ds.fontCaption
                color: root.ds.textSecondary
                bottomPadding: 2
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
                        font.pointSize: root.ds.fontBody
                        color: resultButton.highlighted ? root.ds.accentText : root.ds.text
                    }
                    Label {
                        Layout.fillWidth: true
                        text: rowDelegate.modelData.kind + qsTr("    ") + rowDelegate.modelData.source
                            + qsTr("    ") + rowDelegate.modelData.modified
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.pointSize: root.ds.fontCaption
                        color: root.ds.textSecondary
                    }
                }
                background: Rectangle {
                    radius: root.ds.radiusControl
                    color: resultButton.highlighted ? root.ds.accentSoft
                        : resultButton.hovered ? root.ds.surfaceSubtle : root.ds.surface
                    border.width: 1
                    border.color: resultButton.highlighted || resultButton.visualFocus
                        ? root.ds.accent : root.ds.border
                }
            }
        }
    }
    Label {
        Layout.fillWidth: true
        visible: root.adapter.empty && !root.adapter.busy && !pickerError.visible
        text: root.adapter.emptyText
        color: root.ds.textMuted
        font.pointSize: root.ds.fontBody
        wrapMode: Text.Wrap
    }
    Label {
        objectName: "historyBusy"
        Layout.fillWidth: true
        visible: root.adapter.busy
        text: qsTr("正在处理历史结果，请稍候…")
        textFormat: Text.PlainText
        color: root.ds.textSecondary
        font.pointSize: root.ds.fontBody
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
        color: root.ds.danger
        font.pointSize: root.ds.fontBody
    }
    RowLayout {
        Layout.fillWidth: true
        spacing: root.ds.space2
        Item { Layout.fillWidth: true }
        WorkspaceButton {
            objectName: "historyRefresh"
            ds: root.ds
            size: "sm"
            text: qsTr("刷新")
            enabled: !root.adapter.busy
            onClicked: root.adapter.refresh()
        }
        WorkspaceButton {
            objectName: "historyCancel"
            ds: root.ds
            size: "sm"
            variant: "ghost"
            text: qsTr("取消")
            onClicked: root.adapter.cancel()
        }
        WorkspaceButton {
            objectName: "historyLoad"
            ds: root.ds
            size: "sm"
            variant: "primary"
            text: qsTr("加载选中结果")
            enabled: root.adapter.hasSelection && !root.adapter.busy
            onClicked: root.adapter.loadSelected()
        }
    }
}
