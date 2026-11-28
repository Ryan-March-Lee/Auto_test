pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

ApplicationWindow {
    id: root
    required property var wizard
    required property var welcomeForm
    required property var tokens
    objectName: "configurationWindow"
    title: "PA自动测试系统 v1.0"
    visible: false
    color: tokens.canvas

    Welcome {
        anchors.fill: parent
        visible: root.wizard.page === "welcome"
        form: root.welcomeForm
        theme: root.tokens
        motionEnabled: root.wizard.motionEnabled
    }
    MeasurementButton {
        objectName: "wizardMotion"
        anchors.top: parent.top
        anchors.right: parent.right
        anchors.margins: 12
        theme: root.tokens
        text: root.wizard.motionEnabled ? "关闭动效" : "开启动效"
        onClicked: root.wizard.motionEnabled = !root.wizard.motionEnabled
    }
    MeasurementButton {
        objectName: "discoveryWelcome"
        visible: root.wizard.page === "discovery"
        anchors.bottom: parent.bottom
        anchors.left: parent.left
        anchors.margins: 12
        theme: root.tokens
        text: "返回欢迎页"
        onClicked: root.wizard.returnToWelcome()
    }
}
