pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    color: theme.canvas
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 14
        WizardField {
            id: nameField
            theme: root.theme
            label: "配置名称"
            objectName: "configurationSnapshotName"
            Layout.fillWidth: true
            focusInput: true
            onAccepted: root.form.submit(text)
        }
        RowLayout {
            Layout.fillWidth: true
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "snapshotNameCancel"
                theme: root.theme
                text: "取消"
                onClicked: root.form.cancel()
            }
            MeasurementButton {
                objectName: "snapshotSave"
                theme: root.theme
                text: "保存配置"
                highlighted: true
                onClicked: root.form.submit(nameField.text)
            }
        }
    }
}
