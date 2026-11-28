pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Item {
    id: root
    required property var workspace
    required property var theme
    required property real windowWidth
    required property real windowHeight

    StageResultPicker { adapter: root.workspace.picker }
    Dialog {
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        title: qsTr("加载校准数据")
        visible: root.workspace.calibrationOpen
        onRejected: root.workspace.finishCalibration("")
        contentItem: RowLayout {
            MeasurementButton {
                theme: root.theme
                text: qsTr("线损数据")
                onClicked: root.workspace.finishCalibration("amplifier_cable_loss")
            }
            MeasurementButton {
                theme: root.theme
                text: qsTr("驱动映射数据")
                onClicked: root.workspace.finishCalibration("amplifier_driver_mapping")
            }
            MeasurementButton {
                theme: root.theme
                text: qsTr("取消")
                onClicked: root.workspace.finishCalibration("")
            }
        }
    }
    Dialog {
        objectName: "measurementWiringDialog"
        anchors.centerIn: Overlay.overlay
        width: Math.min(920, root.windowWidth - 32)
        height: Math.min(490, root.windowHeight - 32)
        title: root.workspace.wiring.title
        modal: true
        focus: true
        visible: root.workspace.wiring.dialogOpen
        closePolicy: Popup.CloseOnEscape
        onRejected: root.workspace.wiring.finish(root.workspace.wiring.revision, false)
        contentItem: WiringConfirmation {
            adapter: root.workspace.wiring
            theme: root.theme
            revision: root.workspace.wiring.revision
            confirmation: root.workspace.wiring.confirmation
        }
    }
}
