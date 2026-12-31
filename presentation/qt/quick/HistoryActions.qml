pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 数据可视化的结果浏览动作：加载测试数据 / 打开测试报告 / 另存为，以及频点浏览。
//
// 「加载测试数据」是这一页唯一的主操作；报告与导出是它的下游动作，频点浏览是看图
// 动作，三者用同一条分隔线分成两段，不再挤成一个按钮墙。

ColumnLayout {
    id: root
    required property var adapter
    required property var ds
    spacing: root.ds.space2

    WorkspaceButton {
        objectName: "loadHistory"
        Layout.fillWidth: true
        ds: root.ds
        size: "md"
        variant: "primary"
        text: qsTr("加载测试数据")
        onClicked: root.adapter.request("load")
    }
    WorkspaceButton {
        objectName: "openReport"
        Layout.fillWidth: true
        ds: root.ds
        size: "sm"
        text: qsTr("打开测试报告")
        tip: root.adapter.reportHint
        enabled: root.adapter.canOpenReport
        onClicked: root.adapter.request("report")
    }
    WorkspaceButton {
        objectName: "saveAs"
        Layout.fillWidth: true
        ds: root.ds
        size: "sm"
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

    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 1
        color: root.ds.hairline
    }

    //: 频点翻页与胶片条都在右侧曲线面的工具行里；这里只留一行读数，说明当前看的是哪个频点。
    RowLayout {
        Layout.fillWidth: true
        spacing: root.ds.space2

        Label {
            text: qsTr("当前频点")
            color: root.ds.textSecondary
            font.pointSize: root.ds.fontCaption
        }
        Label {
            objectName: "frequencyLabel"
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignRight
            text: root.adapter.frequencyText
            color: root.ds.text
            font.pointSize: root.ds.fontCaption
            font.weight: Font.DemiBold
            elide: Text.ElideRight
        }
    }
}
