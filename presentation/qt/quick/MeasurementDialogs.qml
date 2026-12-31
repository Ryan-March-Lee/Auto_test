pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量页的弹窗（加载校准数据 / 接线确认）与统一「加载数据」选择器。
//
// 弹窗统一用同一张纸：白面、圆角、细边；标题与动作层级与工作台一致——每个弹窗
// 只有一枚主操作。

Item {
    id: root
    required property var workspace
    required property var theme
    required property real windowWidth
    required property real windowHeight

    MeasurementDesign { id: design; theme: root.theme }

    component DialogPanel: Rectangle {
        radius: design.radiusCard
        color: design.surface
        border.width: 1
        border.color: design.border
    }

    StageResultSelection { adapter: root.workspace.picker; ds: design }

    Dialog {
        id: calibrationDialog
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 0
        title: qsTr("加载校准数据")
        visible: root.workspace.calibrationOpen
        onRejected: root.workspace.finishCalibration("")
        background: DialogPanel { implicitWidth: 460; implicitHeight: 180 }
        header: Label {
            text: calibrationDialog.title
            color: design.text
            font.pointSize: design.fontSection
            font.weight: Font.DemiBold
            padding: design.space4
            bottomPadding: 0
        }
        contentItem: ColumnLayout {
            spacing: design.space3

            Label {
                Layout.fillWidth: true
                Layout.leftMargin: design.space4
                Layout.rightMargin: design.space4
                text: qsTr("选择要载入的校准数据来源。")
                wrapMode: Text.Wrap
                color: design.textSecondary
                font.pointSize: design.fontBody
            }
            //: 两个来源同等重要，没有默认项：都不做主按钮，避免两个主操作互相争抢。
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: design.space4
                Layout.topMargin: 0
                spacing: design.space2
                WorkspaceButton {
                    objectName: "loadCableCalibration"
                    Layout.fillWidth: true
                    ds: design
                    size: "md"
                    variant: "secondary"
                    text: qsTr("线损数据")
                    onClicked: root.workspace.finishCalibration("amplifier_cable_loss")
                }
                WorkspaceButton {
                    objectName: "loadDriverCalibration"
                    Layout.fillWidth: true
                    ds: design
                    size: "md"
                    variant: "secondary"
                    text: qsTr("驱动映射数据")
                    onClicked: root.workspace.finishCalibration("amplifier_driver_mapping")
                }
                WorkspaceButton {
                    objectName: "cancelCalibration"
                    ds: design
                    size: "md"
                    variant: "ghost"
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
        padding: design.space4
        visible: root.workspace.wiring.dialogOpen
        closePolicy: Popup.CloseOnEscape
        onRejected: root.workspace.wiring.finish(root.workspace.wiring.revision, false)
        background: DialogPanel { }
        header: Label {
            text: root.workspace.wiring.title
            color: design.text
            font.pointSize: design.fontSection
            font.weight: Font.DemiBold
            padding: design.space4
            bottomPadding: 0
        }
        contentItem: WiringConfirmation {
            adapter: root.workspace.wiring
            theme: root.theme
            revision: root.workspace.wiring.revision
            confirmation: root.workspace.wiring.confirmation
        }
    }
}
