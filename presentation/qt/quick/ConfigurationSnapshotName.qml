pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Layouts

// 配置命名弹窗：与 Widgets 的命名保存对话框同一外观。
//
// 一行“配置名称”输入框（聚焦时主色描边、非法输入警示描边），下面“取消 / 保存配置”，
// 保存为主操作。
Rectangle {
    id: root
    required property var form
    required property var theme
    color: theme.canvas
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 14
        spacing: 8
        WizardField {
            id: nameField
            theme: root.theme
            label: qsTr("配置名称")
            objectName: "configurationSnapshotName"
            Layout.fillWidth: true
            focusInput: true
            onAccepted: root.form.submit(nameField.text)
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "snapshotNameCancel"
                theme: root.theme
                text: qsTr("取消")
                onClicked: root.form.cancel()
            }
            MeasurementButton {
                objectName: "snapshotSave"
                theme: root.theme
                text: qsTr("保存配置")
                highlighted: true
                onClicked: root.form.submit(nameField.text)
            }
        }
    }
}
