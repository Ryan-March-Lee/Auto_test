pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 数据可视化的结果浏览动作：加载测试数据 / 打开测试报告 / 另存为，以及频点浏览。
//
// 与其它测量页共用 MeasurementButton，层级与配色因此一致：加载是主操作，
// 打开报告与另存为是次要操作，频点浏览用两枚方向按钮夹住当前频点文字。
ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    spacing: 8
    MeasurementButton {
        objectName: "loadHistory"
        Layout.fillWidth: true
        Layout.preferredHeight: 34
        theme: root.theme
        text: qsTr("加载测试数据")
        glyph: "↓"
        highlighted: true
        onClicked: root.adapter.request("load")
    }
    MeasurementButton {
        objectName: "openReport"
        Layout.fillWidth: true
        Layout.preferredHeight: 34
        theme: root.theme
        text: qsTr("打开测试报告")
        ToolTip.text: root.adapter.reportHint
        ToolTip.visible: hovered && root.adapter.reportHint.length > 0
        enabled: root.adapter.canOpenReport
        onClicked: root.adapter.request("report")
    }
    MeasurementButton {
        objectName: "saveAs"
        Layout.fillWidth: true
        Layout.preferredHeight: 34
        theme: root.theme
        text: qsTr("另存为…")
        enabled: root.adapter.canSave
        onClicked: menu.open()
    }
    Menu {
        id: menu
        MenuItem { objectName: "saveJson"; text: qsTr("JSON…"); onTriggered: root.adapter.request("json") }
        MenuItem { objectName: "saveCsv"; text: qsTr("CSV…"); onTriggered: root.adapter.request("csv") }
        MenuItem { objectName: "saveReport"; text: qsTr("测试报告…"); onTriggered: root.adapter.request("reportCopy") }
    }
    Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: root.adapter.borderColor }
    Label {
        text: qsTr("频点浏览")
        color: root.adapter.secondaryText
        font.pointSize: root.theme.fontUiSmall
        font.weight: Font.DemiBold
    }
    RowLayout {
        Layout.fillWidth: true
        spacing: 8
        MeasurementButton {
            objectName: "previousFrequency"
            theme: root.theme
            text: "◀"
            square: true
            Layout.preferredWidth: 40
            Layout.preferredHeight: 34
            Accessible.name: qsTr("上一个频点")
            ToolTip.text: Accessible.name
            ToolTip.visible: hovered
            enabled: root.adapter.hasPrevious
            onClicked: root.adapter.request("previous")
        }
        Label {
            objectName: "frequencyLabel"
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            text: root.adapter.frequencyText
            color: root.theme.text
            font.pointSize: root.theme.fontUiSmall
            font.weight: Font.DemiBold
        }
        MeasurementButton {
            objectName: "nextFrequency"
            theme: root.theme
            text: "▶"
            square: true
            Layout.preferredWidth: 40
            Layout.preferredHeight: 34
            Accessible.name: qsTr("下一个频点")
            ToolTip.text: Accessible.name
            ToolTip.visible: hovered
            enabled: root.adapter.hasNext
            onClicked: root.adapter.request("next")
        }
    }
}
