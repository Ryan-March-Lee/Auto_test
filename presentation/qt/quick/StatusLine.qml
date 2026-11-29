import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

RowLayout {
    id: root
    required property var adapter
    spacing: 8
    implicitHeight: 32
    Label {
        objectName: "statusCaption"
        text: qsTr("最近状态")
        color: root.adapter.secondaryText
        font.bold: true
    }
    TextField {
        id: statusText
        objectName: "statusLine"
        Layout.fillWidth: true
        Layout.preferredHeight: 24
        Layout.minimumHeight: 24
        Layout.maximumHeight: 24
        text: root.adapter.text
        color: root.adapter.textColor
        readOnly: true
        selectByMouse: true
        background: Rectangle { color: "transparent" }
        ToolTip.text: root.adapter.history
        ToolTip.visible: hover.hovered && root.adapter.history !== ""
        HoverHandler { id: hover }
    }
}
