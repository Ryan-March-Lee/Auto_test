pragma ComponentBehavior: Bound
import QtQuick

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
    readonly property real pillHeight: control.theme.actionPillHeight
    readonly property real pillPaddingX: control.theme.actionPillPaddingX
    readonly property real ringIdle: 2.0
    readonly property real ringActive: 5.0
    readonly property real liftOffset: 2.0
    readonly property real pressScale: 0.95

    //: 激活进度（圆形填充与外圈光晕）与上浮进度，各一条时间轴。
    property real fill: 0
    property real lift: 0

    implicitWidth: Math.round(label.implicitWidth + 2 * pillPaddingX + 2 * glowMargin)
    implicitHeight: Math.round(pillHeight + 2 * glowMargin)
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

    //: 胶囊本体：四边留出光晕与投影的余地，悬停时整枚向上抬 2px。
    Item {
        id: surface
        anchors.fill: parent
        y: -control.liftOffset * control.lift
        transformOrigin: Item.Center
        scale: control.pressed && control.cardEnabled ? control.pressScale : 1

        //: 上浮时的柔影：由外到内叠三层低透明度轮廓。
        Rectangle {
            anchors.fill: capsule
            anchors.margins: -4
            y: 2 + 3 * control.lift
            radius: capsule.height / 2 + 4
            color: control.theme.tooltip_bg
            opacity: control.lift * 9 / 255
            visible: control.cardEnabled && control.lift > 0.01
        }
        Rectangle {
            anchors.fill: capsule
            anchors.margins: -2.5
            y: 2 + 2.5 * control.lift
            radius: capsule.height / 2 + 2.5
            color: control.theme.tooltip_bg
            opacity: control.lift * 13 / 255
            visible: control.cardEnabled && control.lift > 0.01
        }

        Rectangle {
            id: capsule
            anchors.fill: parent
            anchors.margins: control.glowMargin
            radius: height / 2
            color: control.cardEnabled ? control.theme.surface : control.theme.disabled_bg
            clip: true

            //: 圆形色块：从中心 10px 半径展开到盖住整枚胶囊。
            Rectangle {
                anchors.centerIn: parent
                readonly property real startRadius: 10
                readonly property real targetRadius:
                    Math.sqrt(capsule.width * capsule.width + capsule.height * capsule.height) / 2 + 2
                readonly property real reach: startRadius + (targetRadius - startRadius) * control.fill
                width: 2 * reach
                height: 2 * reach
                radius: reach
                color: control.pressed ? control.theme.primary_pressed : control.theme.primary
                visible: control.cardEnabled && control.fill > 0
                //: 参考按钮的 ``opacity 0 → 1``：前五分之一就到满，形状仍慢慢铺开。
                opacity: Math.min(1, 0.5 + 2.5 * control.fill)
            }

            //: 文字：压在色块上的部分转白，扫到哪儿白到哪儿。
            Text {
                anchors.centerIn: parent
                text: control.text
                font.family: "Microsoft YaHei UI"
                font.pointSize: control.theme.actionPointSize
                font.weight: Font.DemiBold
                color: !control.cardEnabled ? control.theme.disabled_text
                    : control.outline ? control.theme.text
                    : control.fill > 0 ? control.theme.surface : control.theme.primary
            }
        }

        //: 外圈：不可用是 2px 浅灰边，可用后随填充长成 5px 蓝色光晕；
        //: 描边层级固定 2px 正文色边、白底无填充（Widgets 的 ``OutlineActionButton``）。
        Rectangle {
            anchors.fill: parent
            anchors.margins: control.glowMargin
            radius: height / 2
            color: "transparent"
            border.width: control.outline ? control.ringIdle
                : control.ringIdle + (control.ringActive - control.ringIdle)
                  * (control.cardEnabled ? control.fill : 0)
            border.color: control.outline
                ? (control.cardEnabled ? control.theme.text : control.theme.border_strong)
                : control.cardEnabled
                  ? Qt.rgba(0.184, 0.42, 1, 0.22 + 0.20 * control.fill)
                  : control.theme.border
        }
    }

    //: 键盘焦点框：只在键盘走到这里时画。
    Rectangle {
        anchors.fill: parent
        anchors.margins: control.glowMargin - control.ringActive - 3
        radius: height / 2
        color: "transparent"
        border.width: control.visualFocus ? 2 : 0
        border.color: control.theme.primary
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
