import QtQuick
import QtQuick.Controls.Basic

GroupBox {
    id: group
    required property var theme
    padding: 16
    topPadding: label.implicitHeight + padding + 7
    label: Label {
        x: group.leftPadding
        y: 12
        text: group.title
        color: group.theme.text
        font.bold: true
    }
    background: Rectangle {
        color: group.theme.surface
        border.color: group.theme.border
        radius: parseFloat(group.theme.radius_soft)
    }
}
