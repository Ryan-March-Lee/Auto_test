pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var adapter
    spacing: 8

    Label { Layout.fillWidth: true; text: qsTr("选择一条已归档的历史结果，加载到数据可视化页查看。"); wrapMode: Text.Wrap }
    ListView {
        id: results
        objectName: "historyResults"
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        model: root.adapter.rows
        delegate: Button {
            required property int index
            required property var modelData
            width: results.width
            height: 56
            text: modelData.filename + "    " + modelData.kind + "    " + modelData.source + "    " + modelData.modified
            highlighted: index === root.adapter.selectedIndex
            onClicked: root.adapter.select(index)
            onDoubleClicked: root.adapter.loadSelected()
        }
    }
    Label { Layout.fillWidth: true; visible: root.adapter.empty; text: root.adapter.emptyText; color: "#777777"; wrapMode: Text.Wrap }
    RowLayout {
        Layout.fillWidth: true
        Item { Layout.fillWidth: true }
        Button { text: qsTr("刷新"); onClicked: root.adapter.refresh() }
        Button { text: qsTr("取消"); onClicked: root.adapter.cancel() }
        Button { text: qsTr("加载选中结果"); highlighted: true; enabled: root.adapter.hasSelection; onClicked: root.adapter.loadSelected() }
    }
}
