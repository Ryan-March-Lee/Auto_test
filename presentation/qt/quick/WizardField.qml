import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 配置命名 / 表单字段：与 Widgets 的输入框同一外观（浅灰凹底、1px 细边、8px 圆角）。
//
// 聚焦时底色转白、描边加粗到 2px 主色；非法输入（``invalid``）用警示红描边；
// 不能用时整块转禁用底色与禁用文字。标签用次级文字色小字，与表单其它标签同层。
ColumnLayout {
    id: field
    required property var theme
    required property string label
    property alias text: input.text
    property alias placeholder: input.placeholderText
    //: 请求输入框在出现时拿到焦点（命名弹窗用）。
    property bool focusInput: false
    property bool invalid: false
    signal edited(string value)
    signal accepted()
    spacing: 4

    onFocusInputChanged: if (focusInput) input.forceActiveFocus()
    Component.onCompleted: if (focusInput) input.forceActiveFocus()

    Label {
        text: field.label
        color: field.theme.text_secondary
        font.pointSize: field.theme.fontSmall
    }
    TextField {
        id: input
        objectName: field.objectName + "Input"
        Layout.fillWidth: true
        Layout.preferredHeight: 32
        selectByMouse: true
        Accessible.name: field.label
        color: input.enabled ? field.theme.text : field.theme.disabled_text
        placeholderTextColor: field.theme.text_muted
        font.pointSize: field.theme.fontBody
        leftPadding: 8
        rightPadding: 8
        onTextEdited: field.edited(input.text)
        onAccepted: field.accepted()
        background: Rectangle {
            implicitHeight: 32
            implicitWidth: 80
            radius: field.theme.radiusControl
            color: !input.enabled ? field.theme.disabled_bg
                 : input.activeFocus ? field.theme.surface : field.theme.surface_sunken
            border.width: input.activeFocus ? 2 : 1
            border.color: !input.enabled ? field.theme.border
                        : field.invalid ? field.theme.danger
                        : input.activeFocus ? field.theme.primary : field.theme.border_strong
        }
    }
}
