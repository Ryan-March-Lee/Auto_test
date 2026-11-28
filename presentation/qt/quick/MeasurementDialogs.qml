pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

Item {
    id: root
    required property var workspace
    required property var theme
    required property real windowWidth
    required property real windowHeight

    StageResultPicker { adapter: root.workspace.picker }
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
