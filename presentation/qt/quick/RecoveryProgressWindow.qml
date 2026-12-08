import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Window {
    id: root
    required property var recovery
    required property var theme

    objectName: "recoveryProgressWindow"
    title: qsTr("仪器通信恢复")
    flags: Qt.Dialog | Qt.CustomizeWindowHint | Qt.WindowTitleHint
    color: theme.surface
    width: 480
    minimumWidth: 360
    height: content.implicitHeight + 40
    minimumHeight: content.implicitHeight + 40
    onClosing: function(event) { event.accepted = false }

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 20
        spacing: 10

        Label {
            objectName: "recoveryPhase"
            Layout.fillWidth: true
            text: root.recovery.phaseText
            color: root.theme.text
            font.pointSize: root.theme.fontBody
            font.bold: true
            wrapMode: Text.Wrap
        }
        Label {
            Layout.fillWidth: true
            visible: root.recovery.supply.length > 0
            text: qsTr("电源：%1").arg(root.recovery.supply)
            textFormat: Text.PlainText
            color: root.theme.text
            wrapMode: Text.Wrap
        }
        Label {
            objectName: "recoveryAttempt"
            Layout.fillWidth: true
            visible: root.recovery.attempt > 0
            text: qsTr("已尝试重连：%1 次").arg(root.recovery.attempt)
            textFormat: Text.PlainText
            color: root.theme.text
            wrapMode: Text.Wrap
        }
        Label {
            objectName: "recoveryMessage"
            Layout.fillWidth: true
            visible: text.length > 0
            text: root.recovery.message
            textFormat: Text.PlainText
            color: root.theme.text
            wrapMode: Text.Wrap
        }
        ProgressBar {
            objectName: "recoveryProgress"
            Layout.fillWidth: true
            indeterminate: root.recovery.total === 0
            to: Math.max(1, root.recovery.total)
            value: root.recovery.done
        }
        Label {
            Layout.alignment: Qt.AlignRight
            visible: root.recovery.total > 0
            text: qsTr("%1 / %2").arg(root.recovery.done).arg(root.recovery.total)
            color: root.theme.text
        }
        MeasurementButton {
            objectName: "stopRecoveryMeasurement"
            Layout.alignment: Qt.AlignRight
            theme: root.theme
            text: root.recovery.stopping ? qsTr("正在停止…") : qsTr("停止重连")
            enabled: !root.recovery.stopping
            onClicked: root.recovery.stop()
        }
        Label {
            Layout.fillWidth: true
            visible: !root.recovery.stopping
            text: qsTr("点击“停止重连”将结束本次测量，并执行安全下电。")
            textFormat: Text.PlainText
            color: root.theme.text
            wrapMode: Text.Wrap
        }
    }
}
