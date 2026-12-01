pragma ComponentBehavior: Bound
import QtQuick
import ParityAction 1.0

// 页面主操作胶囊按钮：与 Widgets 的 ``action_button.AnimatedActionButton`` 同一外观与时间轴。
//
// 胶囊高 ``theme.actionPillHeight``（30）、左右内边距 ``theme.actionPillPaddingX``（22）、
// 四边留 ``theme.actionGlowMargin``（8）画光晕、上浮投影与按下缩放；文字
// ``theme.actionPointSize``（10pt）半粗。
//
// - 不可用：浅灰胶囊、灰字、2px 浅灰外圈，不响应悬停；
// - 可用：蓝色圆形色块从中心（直径 20）展开到盖满胶囊（800ms，
//   cubic-bezier(0.23, 1, 0.32, 1)），外圈 2px→5px 蓝色光晕，压住的文字转白；
// - 悬停再上浮 2px（180ms OutCubic），按下整枚缩到 0.95。
//
// 画面整块交给 ``ActionPillPainted``（``QQuickPaintedItem``）：它调用与 Widgets 自绘按钮
// **同一份**画法，圆形色块按胶囊轮廓裁剪，因此“可用”态和 Widgets 一样是圆角，而不再是
// 一块溢出圆角的蓝方块。这里只推进状态与时间轴。
//
// 组件只读 ``theme`` 里的数值与颜色，因此与样式表里的同名令牌同源。
Item {
    id: control
    required property var theme
    property string text: ""
    property bool highlighted: true
    property bool hovered: false
    property bool pressed: false
    property bool visualFocus: false
    property bool cardEnabled: true
    //: 描边层级（Widgets 的 ``OutlineActionButton``）：白底 + 2px 边，没有填充动效。
    property bool outline: false
    signal clicked()

    //: 外圈光晕最宽 5px、上浮 2px、按下缩放留余量：四边各留 8px。
    readonly property real glowMargin: control.theme.actionGlowMargin

    //: 激活进度（圆形填充与外圈光晕）与上浮进度，各一条时间轴。
    property real fill: 0
    property real lift: 0
    //: 这一枚投影进画面里的填充进度：描边层级不播放填充动效。
    property real drawnFill: control.outline ? 0 : control.fill

    implicitWidth: Math.round(label.implicitWidth
        + 2 * control.theme.actionPillPaddingX + 2 * control.glowMargin)
    implicitHeight: Math.round(control.theme.actionPillHeight
        + 2 * control.glowMargin)
    enabled: cardEnabled

    function animateFill(target) {
        fillAnimation.stop();
        const distance = Math.abs(target - control.fill);
        if (distance < 1e-4 || !control.visible) {
            control.fill = target;
            return;
        }
        fillAnimation.duration = Math.max(1, Math.round(control.theme.motionActionFillMs * distance));
        fillAnimation.to = target;
        fillAnimation.start();
    }
    function animateLift(target) {
        liftAnimation.stop();
        const distance = Math.abs(target - control.lift);
        if (distance < 1e-4) {
            control.lift = target;
            return;
        }
        liftAnimation.duration = Math.max(1, Math.round(control.theme.motionActionLiftMs * distance));
        liftAnimation.to = target;
        liftAnimation.start();
    }

    onCardEnabledChanged: {
        if (control.outline) {
            control.fill = 0;
            control.lift = 0;
            return;
        }
        if (control.cardEnabled) {
            control.animateFill(1);
        } else {
            fillAnimation.stop();
            liftAnimation.stop();
            control.fill = 0;
            control.lift = 0;
        }
    }
    onHoveredChanged: {
        if (control.outline) return;
        if (control.cardEnabled) control.animateLift(control.hovered ? 1 : 0);
    }
    //: 页面可能先 ``cardEnabled = true`` 再显示按钮：真正的展开要等用户看得见时再播。
    onVisibleChanged: {
        if (control.visible) {
            if (control.cardEnabled && !control.outline)
                control.animateFill(1);
        } else {
            fillAnimation.stop();
            liftAnimation.stop();
            control.fill = 0;
            control.lift = 0;
        }
    }

    NumberAnimation {
        id: fillAnimation
        target: control
        property: "fill"
        duration: 800
        easing.type: Easing.BezierSpline
        easing.bezierCurve: [0.23, 1, 0.32, 1, 1, 1]
    }
    NumberAnimation {
        id: liftAnimation
        target: control
        property: "lift"
        duration: 180
        easing.type: Easing.OutCubic
    }

    //: 只有排版用的隐藏文字：胶囊宽度按它量。
    Text {
        id: label
        visible: false
        text: control.text
        font.family: "Microsoft YaHei UI"
        font.pointSize: control.theme.actionPointSize
        font.weight: Font.DemiBold
    }

    ActionPillPainted {
        anchors.fill: parent
        text_: control.text
        enabled_: control.cardEnabled
        outline: control.outline
        fill: control.drawnFill
        lift: control.lift
        pressed: control.pressed
        focusVisible: control.visualFocus
    }

    MouseArea {
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: control.cardEnabled ? Qt.PointingHandCursor : Qt.ArrowCursor
        onEntered: control.hovered = true
        onExited: control.hovered = false
        onPressed: control.pressed = true
        onReleased: control.pressed = false
        onClicked: if (control.cardEnabled) control.clicked()
    }
}
