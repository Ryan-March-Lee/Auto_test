pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量页左栏的“最近状态”一行：与 Widgets 的 StatusPanel 同一条面板。
//
// 标题“最近状态”用次级文字色加粗；状态文本只占一行，鼠标可选、tooltip 里留最近
// 几条完整消息（Widgets 侧是 QLabel + tooltip，这里用只读 TextField 保持可选中）。
RowLayout {
    id: root
    required property var adapter
    required property var theme
    property bool opaqueBackground: false
    spacing: 8
    implicitHeight: 32
    Label {
        objectName: "statusCaption"
        text: qsTr("最近状态")
        color: root.adapter.secondaryText
        font.pointSize: root.theme.fontSmall
        font.weight: Font.DemiBold
    }
    TextField {
        id: statusText
        objectName: "statusLine"
        Layout.fillWidth: true
        Layout.preferredHeight: 24
        Layout.minimumHeight: 24
        Layout.maximumHeight: 24
        text: root.adapter.text
        onTextChanged: cursorPosition = 0
        color: root.adapter.textColor
        font.pointSize: root.theme.fontSmall
        readOnly: true
        selectByMouse: true
        leftPadding: 0
        rightPadding: 0
        background: Rectangle { color: root.opaqueBackground ? root.theme.surface : "transparent" }
        ToolTip.text: root.adapter.history
        ToolTip.visible: hover.hovered && root.adapter.history !== ""
        HoverHandler { id: hover }
    }
}
