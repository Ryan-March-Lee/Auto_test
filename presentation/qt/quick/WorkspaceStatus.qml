import QtQuick
import QtQuick.Controls.Basic

Item {
    id: root
    required property var adapter
    implicitWidth: badge.implicitWidth
    implicitHeight: 36
    Label {
        id: badge
        objectName: "workspaceModeBadge"
        anchors.verticalCenter: parent.verticalCenter
        text: root.adapter.text
        padding: 3
        leftPadding: 11
        rightPadding: 11
        color: root.adapter.textColor
        font.bold: true
        font.pointSize: 9
        background: Rectangle {
            objectName: "workspaceModeBadgeBackground"
            color: root.adapter.backgroundColor
            border.color: root.adapter.borderColor
            border.width: 1
            radius: 11
        }
    }
}
