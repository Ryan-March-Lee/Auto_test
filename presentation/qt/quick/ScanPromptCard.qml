pragma ComponentBehavior: Bound
import QtQuick

Item {
    id: card
    required property var theme
    property bool motionEnabled: true
    property bool hovered: false
    property real sweepProgress: 0
    signal clicked()
    objectName: "discoveryScan"
    implicitWidth: 190
    implicitHeight: 252
    width: 190
    height: 252

    Rectangle {
        anchors.fill: parent
        anchors.margins: 8
        y: 6
        radius: parseFloat(card.theme.radius_card)
        color: "#0F172A"
        opacity: 0.15
    }
    Rectangle {
        id: face
        anchors.fill: parent
        radius: parseFloat(card.theme.radius_card)
        color: "#101827"
        border.color: "#526070"
        border.width: 3
        gradient: Gradient {
            GradientStop { position: 0; color: "#1B2734" }
            GradientStop { position: 1; color: "#0B111D" }
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: 10
            radius: Math.max(1, parseFloat(card.theme.radius_card) - 4)
            color: "transparent"
            border.color: "#254647"
            border.width: 1
        }
        Rectangle {
            x: 14
            y: 16 + 196 * card.sweepProgress
            width: parent.width - 28
            height: 1
            color: "#35D7A0"
            opacity: 0.16
        }
        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.verticalCenter: parent.verticalCenter
            anchors.verticalCenterOffset: -7
            text: "查找设备"
            color: "#45E4B2"
            font.family: "Microsoft YaHei UI"
            font.pointSize: 20
            font.bold: true
        }
        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 22
            text: "扫描仪器并选择本次测试设备"
            color: "#A8B7C5"
            font.family: "Microsoft YaHei UI"
            font.pointSize: 8.5
        }
        Row {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.top: parent.top
            anchors.topMargin: 12
            spacing: 4
            Repeater {
                model: 3
                Rectangle {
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
        NumberAnimation { target: card; property: "sweepProgress"; from: 0; to: 1; duration: 2000; easing.type: Easing.InOutSine }
        PauseAnimation { duration: 1000 }
        NumberAnimation { target: card; property: "sweepProgress"; from: 1; to: 0; duration: 2000; easing.type: Easing.InOutSine }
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
    Rectangle {
        anchors.fill: parent
        radius: parseFloat(card.theme.radius_card)
        color: "transparent"
        border.width: card.hovered ? 2 : 0
        border.color: card.theme.primary
    }
}
