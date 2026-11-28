pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var adapter
    property bool grouped: false
    spacing: 8

    Label { Layout.fillWidth: true; text: qsTr("选择一条已归档的历史结果，加载到数据可视化页查看。"); wrapMode: Text.Wrap }
    ListView {
        id: results
        objectName: "historyResults"
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        model: root.adapter.rows
        delegate: ColumnLayout {
            id: row
            required property int index
            required property var modelData
            width: results.width
            Label {
                Layout.fillWidth: true
                visible: root.grouped && text.length > 0
                text: row.modelData.group ?? ""
                textFormat: Text.PlainText
                font.bold: true
            }
            Button {
                id: resultButton
                objectName: "historyRow" + row.index
                Layout.fillWidth: true
                Layout.preferredHeight: 56
                property string details: row.modelData.filename + "    " + row.modelData.kind + "    "
                    + row.modelData.source + "    " + row.modelData.modified
                text: details
                contentItem: Label {
                    text: resultButton.text
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    verticalAlignment: Text.AlignVCenter
                }
                ToolTip.text: details
                ToolTip.visible: hovered
                highlighted: row.index === root.adapter.selectedIndex
                onClicked: root.adapter.select(row.index)
                onDoubleClicked: {
                    root.adapter.select(row.index);
                    root.adapter.loadSelected();
                }
            }
        }
    }
    Label { Layout.fillWidth: true; visible: root.adapter.empty && !pickerError.visible; text: root.adapter.emptyText; color: "#777777"; wrapMode: Text.Wrap }
    Label {
        id: pickerError
        objectName: "historyPickerError"
        Layout.fillWidth: true
        text: root.adapter.errorText ?? ""
        visible: text.length > 0
        textFormat: Text.PlainText
        wrapMode: Text.WrapAnywhere
    }
    RowLayout {
        Layout.fillWidth: true
        Item { Layout.fillWidth: true }
        Button { text: qsTr("刷新"); onClicked: root.adapter.refresh() }
        Button { objectName: "historyCancel"; text: qsTr("取消"); onClicked: root.adapter.cancel() }
        Button { objectName: "historyLoad"; text: qsTr("加载选中结果"); highlighted: true; enabled: root.adapter.hasSelection; onClicked: root.adapter.loadSelected() }
    }
}
