pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 侧栏底部的“最近状态”一行：共享状态适配器的单行展示。
//
// 标题“最近状态”用次级文字色加粗；状态文本只占一行，鼠标可选、tooltip 里留最近
// 几条完整消息。
RowLayout {
    id: root
    required property var adapter
    required property var theme
    property bool opaqueBackground: false
    spacing: 10
    implicitHeight: 36
    Label {
        objectName: "statusCaption"
        text: qsTr("最近状态")
        color: root.adapter.secondaryText
        font.pointSize: root.theme.fontUiSmall
        font.weight: Font.DemiBold
        Layout.alignment: Qt.AlignVCenter
    }
    TextField {
        id: statusText
        objectName: "statusLine"
        Layout.fillWidth: true
        Layout.preferredHeight: 26
        Layout.minimumHeight: 26
        Layout.maximumHeight: 26
        text: root.adapter.text
        onTextChanged: cursorPosition = 0
        color: root.adapter.textColor
        font.pointSize: root.theme.fontUiSmall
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
