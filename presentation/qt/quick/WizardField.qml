import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: field
    required property var theme
    required property string label
    property alias text: input.text
    property alias placeholder: input.placeholderText
    property alias focusInput: input.focus
    property bool invalid: false
    signal edited(string value)
    signal accepted()
    spacing: 4

    Label {
        text: field.label
        color: field.theme.text_secondary
    }
    TextField {
        id: input
        objectName: field.objectName + "Input"
        Layout.fillWidth: true
        selectByMouse: true
        Accessible.name: field.label
        color: field.theme.text
        placeholderTextColor: field.theme.text_secondary
        onTextEdited: field.edited(text)
        onAccepted: field.accepted()
        background: Rectangle {
            implicitHeight: 34
            implicitWidth: 80
            radius: parseFloat(field.theme.radius_control)
            color: input.enabled ? field.theme.surface : field.theme.disabled_bg
            border.color: field.invalid ? field.theme.danger
                         : input.activeFocus ? field.theme.primary : field.theme.border_strong
        }
    }
}
