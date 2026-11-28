pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.readout_body

    component ModeButton: MeasurementButton {
        id: modeButton
        property real sweep: hovered || down ? 1 : 0
        theme: root.theme
        padding: 14
        font.pixelSize: 18
        Behavior on sweep {
            enabled: root.motionEnabled && root.visible
            NumberAnimation { duration: 700; easing.type: Easing.InOutCubic }
        }
        background: Rectangle {
            implicitWidth: 180
            implicitHeight: 52
            radius: height / 2
            color: modeButton.theme.surface
            border.color: modeButton.visualFocus ? modeButton.theme.primary : modeButton.theme.surface
            border.width: modeButton.visualFocus ? 3 : 1
            Rectangle {
                x: 4
                y: 4
                width: (parent.width - 8) * modeButton.sweep
                height: parent.height - 8
                radius: height / 2
                color: modeButton.down ? modeButton.theme.accent_pressed : modeButton.theme.accent
            }
        }
    }
    Image {
        anchors.fill: parent
        source: root.form.background
        fillMode: Image.PreserveAspectCrop
    }
    Rectangle {
        anchors.fill: parent
        gradient: Gradient {
            GradientStop { position: 0; color: "#aa000000" }
            GradientStop { position: 0.55; color: "#66000000" }
            GradientStop { position: 0.85; color: "transparent" }
        }
    }
    ColumnLayout {
        anchors.horizontalCenter: parent.horizontalCenter
        y: Math.max(20, root.height * 0.21)
        spacing: 14
        Label {
            Layout.alignment: Qt.AlignHCenter
            text: "功放自动测试系统"
            font.pixelSize: Math.max(28, Math.min(60, root.width / 25))
            font.bold: true
            color: root.theme.surface
        }
        Label {
            Layout.alignment: Qt.AlignHCenter
            text: "请选择本次测试模式"
            font.pixelSize: 18
            color: root.theme.readout_text
        }
        RowLayout {
            Layout.alignment: Qt.AlignHCenter
            spacing: 12
            ModeButton {
                objectName: "welcomeWithoutDriver"
                text: "无驱放测试"
                onClicked: root.form.chooseMode(false)
            }
            ModeButton {
                objectName: "welcomeWithDriver"
                text: "有驱放测试"
                onClicked: root.form.chooseMode(true)
            }
        }
            MeasurementButton {
            objectName: "welcomeLoadSnapshot"
            Layout.alignment: Qt.AlignHCenter
            theme: root.theme
            text: "加载配置"
            onClicked: root.form.load()
        }
    }
}
