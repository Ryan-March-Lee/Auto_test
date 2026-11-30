pragma ComponentBehavior: Bound
import QtQuick

// “查找设备”卡片按钮：与 Widgets 的 ``scan_card.ScanPromptCard`` 同一张深色卡片。
//
// 尺寸与仪器卡片一致（``theme.cardWidth`` × ``theme.cardHeight``）、``theme.radiusCard``
// 圆角；卡面来自 PhotonCard（45° 近黑渐变、青绿柔光、三团光斑、靛蓝角标、漂浮粒子），
// 卡片外再描 ``theme.scanCardEdgeWidth``（3px）的冷灰边与一圈 1px 内框。
//
// 标题“查找设备”是青绿到天蓝的渐变字（``theme.photonAccent`` → ``theme.photonAccentBlue``，
// 28px、字距 4），底边一行“网段内 全部仪器”（12px、半透明白 + 靛蓝→紫高亮）。
// 扫描线自下而上扫过卡面（2000ms 一去一回、中间停 1000ms），与 Widgets 的环境动效同节奏；
// 悬停时两行字淡到看不见（600ms，与 ``scan_card.HOVER_DURATION`` 同值）。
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

    readonly property int edgeWidth: Math.round(card.theme.scanCardEdgeWidth)

    // 投影：卡片下方一层深色柔边（向下 6px、15% 不透明度）。
    Rectangle {
        anchors.fill: face
        anchors.margins: card.theme.scanBackdropMarginX
        y: 6
        radius: card.theme.radiusCard
        color: "#0F172A"
        opacity: 0.15
    }
    Rectangle {
        id: face
        anchors.fill: parent
        radius: card.theme.radiusCard
        color: card.theme.photonFaceStart
        border.width: card.edgeWidth
        border.color: "#526070"

        PhotonCard {
            anchors.fill: parent
            anchors.margins: card.edgeWidth
            theme: card.theme
            particlePhase: particle.phase
            radius: Math.max(1, card.theme.radiusCard - card.edgeWidth)
        }
        //: 内圈 1px 细框：与 Widgets 的 ``.rim`` 一致。
        Rectangle {
            anchors.fill: parent
            anchors.margins: 10
            radius: Math.max(1, card.theme.radiusCard - 4)
            color: "transparent"
            border.width: 1
            border.color: "#254647"
        }
        //: 扫描线：自下而上扫过卡面（青绿 16% 透明度）。
        Rectangle {
            x: 14
            y: 16 + 196 * (1 - card.sweepProgress)
            width: parent.width - 28
            height: 1
            color: card.theme.photonAccent
            opacity: 0.16
        }

        //: 顶部三颗状态点：第一颗亮青、其余暗青。
        Row {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.top: parent.top
            anchors.topMargin: 12
            spacing: 4
            Repeater {
                model: 3
                delegate: Rectangle {
                    required property int index
                    width: 4
                    height: 4
                    radius: 2
                    color: index === 0 ? "#5AF0C3" : "#315352"
                }
            }
        }

        //: 标题：青绿→天蓝渐变字，28px、字距 4、加粗。
        Text {
            id: title
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.verticalCenter: parent.verticalCenter
            anchors.verticalCenterOffset: -7
            text: qsTr("查找设备")
            font.family: "Microsoft YaHei UI"
            font.pixelSize: 28
            font.bold: true
            font.letterSpacing: 4
            opacity: 1 - card.hovered * 0.72
            color: card.theme.photonAccent
            Behavior on opacity {
                enabled: card.motionEnabled
                NumberAnimation {
                    duration: card.theme.motionScanHoverMs
                    easing.type: Easing.OutCubic
                }
            }
        }
        //: 底边小字：普通词用半透明白，高亮词用靛蓝→紫渐变。
        Row {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 10
            spacing: 5
            opacity: 1 - card.hovered * 0.72
            Behavior on opacity {
                enabled: card.motionEnabled
                NumberAnimation {
                    duration: card.theme.motionScanHoverMs
                    easing.type: Easing.OutCubic
                }
            }
            Text {
                text: qsTr("网段内")
                color: Qt.rgba(1, 1, 1, 0.6)
                font.family: "Microsoft YaHei UI"
                font.pixelSize: 12
                font.letterSpacing: 2
            }
            Text {
                text: qsTr("全部仪器")
                font.family: "Microsoft YaHei UI"
                font.pixelSize: 12
                font.bold: true
                font.letterSpacing: 2
                color: card.theme.photonIndigo
            }
        }
    }

    //: 粒子相位：与 Widgets 的 ``PARTICLE_PERIOD_MS``（2000ms）同周期。
    QtObject {
        id: particle
        property real phase: 0
        NumberAnimation on phase {
            from: 0
            to: 1
            duration: card.theme.photonParticlePeriodMs
            loops: Animation.Infinite
            running: card.motionEnabled && card.visible
        }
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
