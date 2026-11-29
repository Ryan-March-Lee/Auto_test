pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Item {
    id: root
    required property var theme
    property string title: ""
    default property alias content: surfaceContent.data

    implicitWidth: surfaceContent.implicitWidth + 32
    implicitHeight: surfaceContent.implicitHeight + 28

    Rectangle {
        anchors.fill: parent
        radius: parseFloat(root.theme.radius_soft)
        border.width: 1
        border.color: root.theme.border
        gradient: Gradient {
            GradientStop { position: 0; color: root.theme.surface }
            GradientStop { position: 1; color: root.theme.surface_tint }
        }
        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            height: 2
            color: root.theme.card_shadow
            radius: 1
        }
    }

    ColumnLayout {
        id: surfaceContent
        anchors.fill: parent
        anchors.leftMargin: 16
        anchors.rightMargin: 16
        anchors.topMargin: 14
        anchors.bottomMargin: 14
        spacing: 10

        Label {
            visible: root.title.length > 0
            text: root.title
            color: root.theme.primary_pressed
            font.bold: true
            font.pointSize: parseFloat(root.theme.font_small)
        }
    }
}
