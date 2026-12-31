pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 工作台按钮：测量面里所有动作的唯一实现。
//
// 层级只由 ``variant`` 声明，尺寸只由 ``size`` 声明，组件自己不再写颜色：
//   primary   —— 唯一主操作（开始 / 继续测量）。实心强调色，全屏只应出现一枚；
//   secondary —— 次要操作（加载数据、查看连接图）。白面细边，悬停才转强调色；
//   ghost     —— 工具动作（缩放、频点翻页）。无底无边，悬停浮出浅底；
//   stop      —— 停止测量。危险描边 + 危险文字，只有测量进行中才可用；
//   danger    —— 破坏性确认（删除任务）。实心危险色。
//
// ``size`` 给三档高度（30 / 36 / 44），``square`` 让宽高相等（图标按钮），
// ``glyph`` 在文字左侧加一枚引导字形并保持文字居中，``tip`` 为空时不挂提示。

Button {
    id: control
    required property var ds
    property string variant: "secondary"
    property string size: "md"
    property bool square: false
    property string glyph: ""
    property string tip: ""

    readonly property bool primary: control.variant === "primary"
    readonly property bool dangerFill: control.variant === "danger"
    readonly property bool stopTone: control.variant === "stop"
    readonly property bool ghost: control.variant === "ghost"
    readonly property int controlHeight: control.size === "lg" ? 44 : control.size === "sm" ? 30 : 36
    readonly property int padH: control.size === "lg" ? 22 : control.size === "sm" ? 12 : 16

    readonly property color faceColor: !control.enabled ? control.ds.disabledBg
        : control.primary ? (control.down ? control.ds.accentPressed
            : control.hovered ? control.ds.accentHover : control.ds.accent)
        : control.dangerFill ? (control.down ? control.ds.dangerPressed
            : control.hovered ? control.ds.danger : control.ds.danger)
        : control.stopTone ? (control.down ? control.ds.dangerSoft : control.ds.surface)
        : control.ghost ? (control.down ? control.ds.surfaceSunken
            : control.hovered ? control.ds.surfaceSunken : "transparent")
        : control.down ? control.ds.accentSoft
        : control.hovered ? control.ds.surfaceSubtle : control.ds.surface

    readonly property color edgeColor: !control.enabled ? control.ds.border
        : control.primary || control.dangerFill ? "transparent"
        : control.stopTone ? control.ds.danger
        : control.ghost ? "transparent"
        : control.down ? control.ds.accent
        : control.hovered ? control.ds.accent : control.ds.borderStrong

    readonly property color labelColor: !control.enabled ? control.ds.disabledText
        : control.primary || control.dangerFill ? control.ds.textOnAccent
        : control.stopTone ? control.ds.danger
        : control.ghost ? (control.hovered ? control.ds.text : control.ds.textSecondary)
        : control.down || control.hovered ? control.ds.accentText : control.ds.text

    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    padding: 0
    implicitHeight: control.controlHeight
    implicitWidth: control.square
        ? control.controlHeight
        : Math.max(control.controlHeight, contentRow.implicitWidth + 2 * control.padH)
    font.pointSize: control.size === "sm" ? control.ds.fontCaption : control.ds.fontBody
    font.weight: control.primary || control.dangerFill ? Font.DemiBold : Font.Medium

    Keys.onReturnPressed: function (event) {
        if (!event.isAutoRepeat)
            control.click();
    }
    Keys.onEnterPressed: function (event) {
        if (!event.isAutoRepeat)
            control.click();
    }

    ToolTip {
        visible: control.hovered && control.tip.length > 0
        delay: 400
        text: control.tip
    }

    contentItem: RowLayout {
        id: contentRow
        spacing: 6

        Text {
            id: glyphLabel
            visible: control.glyph.length > 0
            text: control.glyph
            font: control.font
            color: control.labelColor
            Layout.alignment: Qt.AlignVCenter
        }
        Text {
            Layout.fillWidth: true
            text: control.text
            font: control.font
            color: control.labelColor
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        Item {
            visible: glyphLabel.visible
            Layout.preferredWidth: glyphLabel.implicitWidth
        }
    }

    background: Item {
        //: 焦点环只在键盘走到这里时出现，鼠标点击不画。
        Rectangle {
            anchors.fill: parent
            anchors.margins: -3
            radius: control.ds.radiusControl + 3
            color: "transparent"
            border.width: control.visualFocus ? 2 : 0
            border.color: control.ds.accent
        }
        Rectangle {
            anchors.fill: parent
            radius: control.ds.radiusControl
            color: control.faceColor
            border.width: control.ghost ? 0 : 1
            border.color: control.edgeColor
        }
        //: 主操作顶边的一线高光：让实心按钮有"被托起"的体积感，不改变色相。
        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.leftMargin: 1
            anchors.rightMargin: 1
            anchors.topMargin: 1
            height: 1
            radius: 1
            color: "#FFFFFF"
            opacity: control.enabled && (control.primary || control.dangerFill) ? 0.28 : 0
        }
    }
}
