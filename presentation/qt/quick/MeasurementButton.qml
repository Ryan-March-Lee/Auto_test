pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 页面按钮：与 Widgets 入口的 QPushButton 同一套外观。
//
// 层级由 ``highlighted`` 声明（对应 QSS 的 variant="primary" 与默认 secondary）：
// - 次要（默认）：白色竖向渐变面、1px 冷蓝描边、底部 2px 承托边、正文色；
// - 主要（highlighted）：主色渐变面、主色描边、底部 2px 深主色边、白字加粗。
//
// 悬停只换描边与文字（次要转主色），按下填充浅主色并下沉；圆角、字号、颜色全部来自
// quick_theme，因此与样式表逐项同源。
Button {
    id: control
    required property var theme
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    padding: 0
    implicitHeight: 32
    implicitWidth: Math.max(48, contentItem.implicitWidth + 2 * 14)
    font.family: "Microsoft YaHei UI"
    font.pointSize: control.theme.fontBase
    font.weight: control.highlighted ? Font.DemiBold : Font.Medium
    Keys.onReturnPressed: function (event) {
        if (!event.isAutoRepeat)
            control.click();
    }
    Keys.onEnterPressed: function (event) {
        if (!event.isAutoRepeat)
            control.click();
    }

    contentItem: Text {
        id: label
        text: control.text
        font: control.font
        color: !control.enabled ? control.theme.disabled_text
            : control.highlighted ? control.theme.surface
            : control.down ? control.theme.primary_pressed
            : control.hovered ? control.theme.primary : control.theme.text
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    background: Item {
        id: surface

        Rectangle {
            id: face
            anchors.fill: parent
            radius: control.theme.radiusControl
            border.width: 1
            border.color: !control.enabled ? control.theme.border
                : control.highlighted ? control.theme.primary
                : control.down ? control.theme.primary_hover
                : control.hovered ? control.theme.primary : control.theme.border_strong
            gradient: Gradient {
                GradientStop {
                    position: 0
                    color: !control.enabled ? control.theme.disabled_bg
                        : control.highlighted ? control.theme.primary_top
                        : control.down ? control.theme.primary_soft
                        : control.theme.button_face_top
                }
                GradientStop {
                    position: 1
                    color: !control.enabled ? control.theme.disabled_bg
                        : control.highlighted ? (control.hovered ? control.theme.primary_hover
                            : control.theme.primary)
                        : control.down ? control.theme.primary_soft
                        : control.theme.button_face_bottom
                }
            }
        }
        // 底部 2px 承托边：QSS 的 border-bottom 在 Rectangle 上画不出来，单独铺一条。
        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            height: 2
            radius: control.theme.radiusControl
            color: !control.enabled ? control.theme.border
                : control.highlighted ? control.theme.primary_pressed
                : control.theme.button_shadow
            visible: !control.down
        }
        // 焦点框：只在键盘走到这里时画（与样式表的 :focus 描边一致）。
        Rectangle {
            anchors.fill: parent
            anchors.margins: -2
            radius: control.theme.radiusControl + 2
            color: "transparent"
            border.width: control.visualFocus ? 2 : 0
            border.color: control.theme.primary
        }
    }
}
