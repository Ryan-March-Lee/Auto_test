pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 页面按钮：与 Widgets 入口的 QPushButton 同一套外观。
//
// 层级由 ``highlighted`` 与 ``ghost`` 声明（对应 QSS 的 variant）：
// - 次要（默认）：白色竖向渐变面、1px 冷蓝描边、底部 2px 承托边、正文色；
// - 主要（highlighted）：主色渐变面、主色描边、底部 2px 深主色边、白字加粗；
// - 幽灵（ghost）：透明底、透明边、主色文字，悬停填充浅主色（QSS variant="ghost"）；
//   禁用时回到普通按钮的灰底灰字（QSS 的 ``QPushButton[variant="ghost"]:disabled``）。
//
// 悬停只换描边与文字（次要转主色），按下填充浅主色并下沉；圆角、字号、颜色全部来自
// quick_theme，因此与样式表逐项同源。
Button {
    id: control
    required property var theme
    property bool ghost: false
    property bool square: false
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    padding: 0
    implicitHeight: 32
    //: 与 QSS 的 ``QPushButton`` sizeHint 同一条公式：左右内边距各 14，再加左右各 1px
    //: 描边（样式表把 ``border`` 算进控件内部，布局尺寸因此要多出这 2px）。
    implicitWidth: Math.max(48, contentItem.implicitWidth + 2 * 14 + 2)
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
            : control.ghost ? (control.down || control.hovered ? control.theme.primary_pressed
                : control.theme.primary)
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
            radius: control.square ? 0 : control.theme.radiusControl
            border.width: control.ghost
                ? (control.enabled ? (control.hovered ? 1 : 0) : 1)
                : 1
            border.color: !control.enabled ? control.theme.border
                : control.ghost ? (control.down ? control.theme.primary_soft_border
                    : control.hovered ? control.theme.primary_soft_border : "transparent")
                : control.highlighted ? control.theme.primary
                : control.down ? control.theme.primary_hover
                : control.hovered ? control.theme.primary : control.theme.border_strong
            gradient: Gradient {
                GradientStop {
                    position: 0
                    color: !control.enabled ? control.theme.disabled_bg
                        : control.ghost ? (control.down ? control.theme.primary_soft_border
                            : control.hovered ? control.theme.primary_soft : "transparent")
                        : control.highlighted ? control.theme.primary_top
                        : control.down ? control.theme.primary_soft
                        : control.theme.button_face_top
                }
                GradientStop {
                    position: 1
                    color: !control.enabled ? control.theme.disabled_bg
                        : control.ghost ? (control.down ? control.theme.primary_soft_border
                            : control.hovered ? control.theme.primary_soft : "transparent")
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
            radius: control.square ? 0 : control.theme.radiusControl
            color: !control.enabled ? control.theme.border
                : control.highlighted ? control.theme.primary_pressed
                : control.theme.button_shadow
            visible: !control.down && !control.ghost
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
