import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var adapter
    spacing: 8
    Button { objectName: "loadHistory"; Layout.fillWidth: true; text: qsTr("加载测试数据"); highlighted: true; onClicked: root.adapter.request("load") }
    Button { objectName: "openReport"; Layout.fillWidth: true; text: qsTr("打开测试报告"); ToolTip.text: root.adapter.reportHint; ToolTip.visible: hovered; enabled: root.adapter.canOpenReport; onClicked: root.adapter.request("report") }
    Button { objectName: "saveAs"; Layout.fillWidth: true; text: qsTr("另存为…"); enabled: root.adapter.canSave; onClicked: menu.open() }
    Menu {
        id: menu
        MenuItem { objectName: "saveJson"; text: qsTr("JSON…"); onTriggered: root.adapter.request("json") }
        MenuItem { objectName: "saveCsv"; text: qsTr("CSV…"); onTriggered: root.adapter.request("csv") }
        MenuItem { objectName: "saveReport"; text: qsTr("测试报告…"); onTriggered: root.adapter.request("reportCopy") }
    }
    Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: root.adapter.borderColor }
    Label { text: qsTr("频点浏览"); color: root.adapter.secondaryText }
    RowLayout {
        Layout.fillWidth: true
        Button { objectName: "previousFrequency"; text: "◀"; Accessible.name: qsTr("上一个频点"); ToolTip.text: Accessible.name; ToolTip.visible: hovered; enabled: root.adapter.hasPrevious; onClicked: root.adapter.request("previous") }
        Label { objectName: "frequencyLabel"; Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter; text: root.adapter.frequencyText }
        Button { objectName: "nextFrequency"; text: "▶"; Accessible.name: qsTr("下一个频点"); ToolTip.text: Accessible.name; ToolTip.visible: hovered; enabled: root.adapter.hasNext; onClicked: root.adapter.request("next") }
    }
}
