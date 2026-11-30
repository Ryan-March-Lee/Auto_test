import QtQuick
import QtQuick.Controls.Basic

// 行内字段：标签在左、输入框在右，与 Widgets 配置页的 ``QGridLayout`` 表单同版式。
//
// 标签是 9.5pt 正文色（QSS 的普通 QLabel）；输入框固定 140 宽、32 高（``ConfigField``）。
// 输入框的 ``objectName`` 由调用方给出 ``<fieldKey>Input``，与 WizardField 的约定一致，
// 集成用例按它取值。
Item {
    id: field
    required property var theme
    required property string fieldKey
    property string labelText: ""
    property bool labelVisible: true
    property string placeholder: ""
    property bool invalid: false
    property alias text: editor.text
    property alias editor: editor
    signal edited(string value)

    implicitWidth: labelVisible
        ? (label.implicitWidth + 6 + widthInput) : widthInput
    implicitHeight: 32
    readonly property int widthInput: 140

    Label {
        id: label
        anchors.left: parent.left
        anchors.verticalCenter: parent.verticalCenter
        visible: field.labelVisible
        text: field.labelText
        color: field.theme.text
        font.pointSize: field.theme.fontBody
    }
    ConfigField {
        id: editor
        objectName: field.fieldKey + "Input"
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        width: field.widthInput
        theme: field.theme
        invalid: field.invalid
        placeholderText: field.placeholder
        onTextEdited: field.edited(editor.text)
    }
}
