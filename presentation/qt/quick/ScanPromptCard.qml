pragma ComponentBehavior: Bound
import QtQuick
import ParityCard 1.0

// “查找设备”卡片按钮：与 Widgets 的 ``scan_card.ScanPromptCard`` 同一张深色卡片。
//
// 卡面整块交给 ``ScanCardPainted``：它调用 ``scan_card.paint_scan_card``，与 Widgets
// 的 ``ScanPromptCard.paintEvent`` 共用同一份画法——预渲染卡面（45° 近黑渐变、青绿柔光、
// 三团光斑、靛蓝角标）、四条横向光带、自上而下的扫描线、六个外飘粒子、青绿→天蓝渐变
// 标题、底边半透明副标题与高亮词、125° 镜面高光，以及 3px 的 ``EDGE`` 描边。因此卡面
// 的每一层都与 Widgets 逐项同源，不再各画一套。
//
// 时间轴仍在 QML 里按 Widgets 的时长推进：扫描线 2000ms 一去一回、中间停 1000ms；粒子
// 相位取 ``theme.photonParticlePeriodMs``（2000ms）；悬停时两行字淡到看不见（600ms，
// ``theme.motionScanHoverMs`` 与 ``scan_card_metrics.HOVER_DURATION`` 同值）。
Item {
    id: card
    required property var theme
    property bool motionEnabled: true
    property bool hovered: false
    property real sweepProgress: 0
    signal clicked()

    implicitWidth: card.theme.cardWidth
    implicitHeight: card.theme.cardHeight
    width: card.theme.cardWidth
    height: card.theme.cardHeight

    //: 悬停淡出的进度（0..1）：按下立刻回到 0 之外，方向与 Widgets 的 0.6s 时间轴一致。
    property real hoverProgress: 0
    Behavior on hoverProgress {
        enabled: card.motionEnabled
        NumberAnimation {
            duration: card.theme.motionScanHoverMs
            easing.type: Easing.BezierSpline
            //: ``cubic-bezier(0.175, 0.885, 0.32, 1.275)``（``scan_card.HOVER_CURVE``）。
            easing.bezierCurve: [0.175, 0.885, 0.32, 1.275, 1, 1]
        }
    }
    onHoveredChanged: hoverProgress = hovered ? 1 : 0
    onMotionEnabledChanged: if (!motionEnabled) hoverProgress = hovered ? 1 : 0

    //: 投影：卡片背后那层装饰，与 Widgets 的 ``_CardBackdrop`` 同一组五层描边。
    //:
    //: Widgets 的投影画在一张与卡片同级的覆盖层上，而那个覆盖层的父控件（结果区里的
    //: 引导区）正好止于卡片下沿，因此投影只在左右与上方露出来，下沿被父控件裁掉。
    //: 这里用同样大小的覆盖层重现这一条：三边各让 8px，下沿与卡片齐平。
    Item {
        anchors.fill: parent
        anchors.leftMargin: -8
        anchors.topMargin: -8
        anchors.rightMargin: -8
        clip: true
        CardShadowPainted {
            anchors.fill: parent
            radius: card.theme.radiusCard
            insetLeft: 8
            insetTop: 8
            insetRight: 8
            insetBottom: 0
        }
    }

    ScanCardPainted {
        anchors.fill: parent
        hover: card.hoverProgress
        ambient: card.sweepProgress
        particlePhase: card.particlePhase
    }

    //: 粒子相位：与 Widgets 的 ``PARTICLE_PERIOD_MS``（2000ms）同周期。相位放在根属性上，
    //: 截图/低动效环境可以把两端的粒子冻在同一刻。
    property real particlePhase: 0
    NumberAnimation on particlePhase {
        from: 0
        to: 1
        duration: card.theme.photonParticlePeriodMs
        loops: Animation.Infinite
        running: card.motionEnabled && card.visible
    }

    //: 扫描线 2000ms 一去、停 1000ms、2000ms 一回、再停 1000ms。
    SequentialAnimation {
        running: card.motionEnabled && card.visible
        loops: Animation.Infinite
        NumberAnimation {
            target: card
            property: "sweepProgress"
            from: 0
            to: 1
            duration: 2000
            easing.type: Easing.InOutSine
        }
        PauseAnimation { duration: 1000 }
        NumberAnimation {
            target: card
            property: "sweepProgress"
            from: 1
            to: 0
            duration: 2000
            easing.type: Easing.InOutSine
        }
        PauseAnimation { duration: 1000 }
    }

    MouseArea {
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onEntered: card.hovered = true
        onExited: card.hovered = false
        onClicked: card.clicked()
    }
}
