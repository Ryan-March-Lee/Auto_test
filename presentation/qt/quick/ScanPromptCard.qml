pragma ComponentBehavior: Bound
import QtQuick

// “查找设备”卡片按钮：与 Widgets 的 scan_card.ScanPromptCard 同一张深色卡片。
//
// 尺寸与仪器卡片一致（190×252，CARD_WIDTH × CARD_HEIGHT）、8px 圆角；卡面是深色渐变
// （#1B2734 → #0B111D）、3px #526070 描边、内圈 1px #254647 细框，正中一行青绿渐变
// 标题“查找设备”（20pt 加粗）、底边一行灰青说明；自下而上扫过的青绿扫描线 2000ms
// 一去一回（InOutSine，中间停 1000ms 一次），与 Widgets 的环境动效同节奏。
Item {
    id: card
    required property var theme
    property bool motionEnabled: true
    property bool hovered: false
    property real sweepProgress: 0
    signal clicked()
    objectName: "discoveryScan"
    //: 与 device_cards.CARD_WIDTH / CARD_HEIGHT 一致。
    implicitWidth: 190
    implicitHeight: 252
    width: 190
    height: 252

    // 投影：卡片下方一层深色柔边（向下 6px、15% 不透明度）。
    Rectangle {
        anchors.fill: face
        anchors.margins: 8
        y: 6
        radius: card.theme.radiusCard
        color: "#0F172A"
        opacity: 0.15
    }
    Rectangle {
        id: face
        anchors.fill: parent
        radius: card.theme.radiusCard
        color: "#101827"
        border.width: 3
        border.color: "#526070"
        gradient: Gradient {
            GradientStop { position: 0; color: "#1B2734" }
            GradientStop { position: 1; color: "#0B111D" }
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: 10
            radius: Math.max(1, card.theme.radiusCard - 4)
            color: "transparent"
            border.width: 1
            border.color: "#254647"
        }
        // 扫描线：自下而上扫过卡面（青绿 16% 透明度），与 Widgets 的扫描线同节奏。
        Rectangle {
            x: 14
            y: 16 + 196 * (1 - card.sweepProgress)
            width: parent.width - 28
            height: 1
            color: "#35D7A0"
            opacity: 0.16
        }
        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.verticalCenter: parent.verticalCenter
            anchors.verticalCenterOffset: -7
            text: qsTr("查找设备")
            color: "#45E4B2"
            font.family: "Microsoft YaHei UI"
            font.pointSize: 20
            font.bold: true
            style: Text.Outline
            styleColor: "#0B111D"
        }
        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 22
            text: qsTr("扫描仪器并选择本次测试设备")
            color: "#A8B7C5"
            font.family: "Microsoft YaHei UI"
            font.pointSize: 8.5
        }
        // 顶部三颗状态点：第一颗亮青、其余暗青。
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
    }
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
    // 悬停：主色 2px 描边（与 Widgets 自绘按钮的悬停反馈一致）。
    Rectangle {
        anchors.fill: parent
        radius: card.theme.radiusCard
        color: "transparent"
        border.width: card.hovered ? 2 : 0
        border.color: card.theme.primary
    }
}
