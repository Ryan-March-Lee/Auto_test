pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

ApplicationWindow {
    id: root
    required property var wizard
    required property var welcomeForm
    required property var discoveryForm
    required property var rackForm
    required property var testForm
    required property var powerForm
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
    Loader {
        anchors.fill: parent
        active: root.wizard.page === "discovery"
        sourceComponent: DeviceDiscovery {
            form: root.discoveryForm
            theme: root.tokens
            motionEnabled: root.wizard.motionEnabled
        }
    }
    Loader {
        anchors.fill: parent
        active: root.wizard.page === "rack"
        sourceComponent: RackOverview { form: root.rackForm; theme: root.tokens }
    }
    Loader {
        anchors.fill: parent
        active: root.wizard.page === "power"
        sourceComponent: PowerConfigurationForm { form: root.powerForm; theme: root.tokens }
    }
    Loader {
        anchors.fill: parent
        active: root.wizard.page === "test"
        sourceComponent: TestConfigurationForm { form: root.testForm; theme: root.tokens }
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
}
