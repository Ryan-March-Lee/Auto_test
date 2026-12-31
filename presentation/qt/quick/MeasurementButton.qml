pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 页面按钮：工作台里所有动作按钮的唯一实现。
//
// 层级由 ``highlighted`` 与 ``ghost`` 声明（对应样式表 variant）：
// - 次要（默认）：白色竖向渐变面、1px 冷蓝描边、底部 2px 承托边、正文色；
// - 主要（highlighted）：主色渐变面、主色描边、底部 2px 深主色边、白字加粗；
// - 幽灵（ghost）：透明底、透明边、主色文字，悬停填充浅主色；
//   禁用时回到普通按钮的灰底灰字。
//
// 可选 ``glyph`` 在文字左侧加一个引导字形（如 “▶”“■”），右侧留同宽的占位，
// 因此文字仍然精确居中；``text`` 本身不变，用例按 text 断言时不受影响。
// 字号取 ``theme.fontUiBase``（比样式表大一档），圆角、颜色全部来自 quick_theme。
Button {
    id: control
    required property var theme
    property bool ghost: false
    property bool square: false
    //: 可选的引导字形；为空时按钮就是原来的居中文字。
    property string glyph: ""
    readonly property color labelColor: !control.enabled ? control.theme.disabled_text
        : control.ghost ? (control.down || control.hovered ? control.theme.primary_pressed
            : control.theme.primary)
        : control.highlighted ? control.theme.surface
        : control.down ? control.theme.primary_pressed
        : control.hovered ? control.theme.primary : control.theme.text
    //: 左右内边距：用于 implicitWidth 的计算（Control 的 horizontalPadding 是 FINAL 属性，不能覆盖）。
    readonly property int padH: 16
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    padding: 0
    implicitHeight: 36
    //: 内容宽 + 左右各 16px 内边距 + 左右各 1px 描边。
    implicitWidth: Math.max(56, contentItem.implicitWidth + 2 * control.padH + 2)
    //: 显式给出中文回退链（QML Font 值类型只认单一 family，这里仍写一个含中文回退
    //: 链的字体族名，让 Qt 在缺字形时能找到回退字体）。
    font.family: "Microsoft YaHei UI"
    font.pointSize: control.theme.fontUiBase
    font.weight: control.highlighted ? Font.DemiBold : Font.Medium
    Keys.onReturnPressed: function (event) {
        if (!event.isAutoRepeat)
            control.click();
    }
    Keys.onEnterPressed: function (event) {
        if (!event.isAutoRepeat)
            control.click();
    }

    contentItem: RowLayout {
        id: content
        spacing: 6
        //: 左侧字形：只在声明了 glyph 时出现。
        Text {
            id: glyphLabel
            objectName: "buttonGlyph"
            visible: control.glyph.length > 0
            text: control.glyph
            font: control.font
            color: control.labelColor
            Layout.alignment: Qt.AlignVCenter
        }
        Text {
            id: label
            Layout.fillWidth: true
            text: control.text
            font: control.font
            color: control.labelColor
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        //: 与字形同宽的占位，保证带字形时文字仍在按钮正中。
        Item {
            visible: glyphLabel.visible
            Layout.preferredWidth: glyphLabel.implicitWidth
        }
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
        // 焦点框：只在键盘走到这里时画。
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
