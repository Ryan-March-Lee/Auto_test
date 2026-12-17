pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量页的弹窗（加载校准数据 / 接线确认）。两者的标题排版与按钮层级与 Widgets 一致。
Item {
    id: root
    required property var workspace
    required property var theme
    required property real windowWidth
    required property real windowHeight

    component DialogPanel: Rectangle {
        radius: root.theme.radiusSoft
        color: root.theme.surface
        border.width: 1
        border.color: root.theme.border
    }

    StageResultSelection { adapter: root.workspace.picker }
    Dialog {
        id: calibrationDialog
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        title: qsTr("加载校准数据")
        visible: root.workspace.calibrationOpen
        onRejected: root.workspace.finishCalibration("")
        background: DialogPanel { implicitWidth: 420; implicitHeight: 150 }
        contentItem: ColumnLayout {
            spacing: 10
            Label {
                Layout.fillWidth: true
                text: qsTr("选择要载入的校准数据来源。")
                wrapMode: Text.Wrap
                color: root.theme.text
                font.pointSize: root.theme.fontBody
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 10
                MeasurementButton {
                    objectName: "loadCableCalibration"
                    theme: root.theme
                    text: qsTr("线损数据")
                    onClicked: root.workspace.finishCalibration("amplifier_cable_loss")
                }
                MeasurementButton {
                    objectName: "loadDriverCalibration"
                    theme: root.theme
                    text: qsTr("驱动映射数据")
                    onClicked: root.workspace.finishCalibration("amplifier_driver_mapping")
                }
                Item { Layout.fillWidth: true }
                MeasurementButton {
                    objectName: "cancelCalibration"
                    theme: root.theme
                    text: qsTr("取消")
                    onClicked: root.workspace.finishCalibration("")
                }
            }
        }
    }
    Dialog {
        objectName: "measurementWiringDialog"
        anchors.centerIn: Overlay.overlay
        width: Math.min(920, root.windowWidth - 32)
        height: Math.min(root.workspace.wiring.preferredHeight, root.windowHeight - 32)
        title: root.workspace.wiring.title
        modal: true
        focus: true
        visible: root.workspace.wiring.dialogOpen
        closePolicy: Popup.CloseOnEscape
        onRejected: root.workspace.wiring.finish(root.workspace.wiring.revision, false)
        background: DialogPanel { }
        contentItem: WiringConfirmation {
            adapter: root.workspace.wiring
            theme: root.theme
            revision: root.workspace.wiring.revision
            confirmation: root.workspace.wiring.confirmation
        }
    }
}
