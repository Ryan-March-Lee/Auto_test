pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 配置页的数值输入框：与 Widgets 的 ``NumericTextField``（QLineEdit）同一外观。
//
// 凹底（surface_sunken）、1px 冷蓝细边、8px 圆角、左右 8px 内边距、9.5pt 正文、32 高；
// 聚焦时转白底、描边加粗到 2px 主色（QSS 的 ``QLineEdit:focus``）；非法输入用警示红描边；
// 禁用时整块转灰底灰字。
TextField {
    id: input
    required property var theme
    property bool invalid: false

    implicitWidth: 140
    implicitHeight: 32
    height: 32
    selectByMouse: true
    color: input.enabled ? input.theme.text : input.theme.disabled_text
    placeholderTextColor: input.theme.text_muted
    font.family: "Microsoft YaHei UI"
    font.pointSize: input.theme.fontBody
    leftPadding: 8
    rightPadding: 8
    verticalAlignment: TextInput.AlignVCenter

    background: Rectangle {
        implicitHeight: 32
        radius: input.theme.radiusControl
        color: !input.enabled ? input.theme.disabled_bg
             : input.activeFocus ? input.theme.surface : input.theme.surface_sunken
        border.width: input.activeFocus ? 2 : 1
        border.color: !input.enabled ? input.theme.border
                    : input.invalid ? input.theme.danger
                    : input.activeFocus ? input.theme.primary : input.theme.border
    }
}
