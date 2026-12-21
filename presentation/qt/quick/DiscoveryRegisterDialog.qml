pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 显式登记对话框：角色必选、确认前显示型号规则提示；只调用 DiscoverySession。
Rectangle {
    id: root
    required property var form
    required property var theme
    implicitWidth: 480
    implicitHeight: 340
    color: root.theme.canvas
    radius: root.theme.radiusSoft
    border.width: 1
    border.color: root.theme.border_strong

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 10

        Label {
            Layout.fillWidth: true
            text: qsTr("登记设备")
            color: root.theme.text
            font.pointSize: root.theme.fontSection
            font.weight: Font.DemiBold
        }
        Label {
            objectName: "registerDeviceNameLabel"
            Layout.fillWidth: true
            text: root.form.registerDeviceName
            color: root.theme.text_secondary
            font.pointSize: root.theme.fontBody
            elide: Text.ElideRight
        }
        Label {
            Layout.fillWidth: true
            text: qsTr("选择设备类别（必选）")
            color: root.theme.text
            font.pointSize: root.theme.fontBody
        }
        Row {
            spacing: 8
            Repeater {
                model: root.form.registerRoles
                delegate: MeasurementButton {
                    required property var modelData
                    objectName: "registerRole_" + modelData.value
                    theme: root.theme
                    text: modelData.label
                    highlighted: root.form.registerSelectedRole === modelData.value
                    enabled: root.form.state.registering !== true
                        && root.form.registerDialogOpen
                    onClicked: root.form.chooseRegisterRole(modelData.value)
                }
            }
        }
        Text {
            objectName: "modelSupportLabel"
            Layout.fillWidth: true
            visible: root.form.registerModelSupportText.length > 0
            text: root.form.registerModelSupportText
            color: root.theme.text
            font.pointSize: root.theme.fontBody
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
        }
        Text {
            objectName: "registerErrorLabel"
            Layout.fillWidth: true
            visible: root.form.registerError.length > 0
            text: root.form.registerError
            color: root.theme.warning
            font.pointSize: root.theme.fontSmall
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
        }
        Label {
            objectName: "registerBusyLabel"
            Layout.fillWidth: true
            visible: root.form.state.registering === true
            text: qsTr("正在登记，请稍候…")
            color: root.theme.text_secondary
            font.pointSize: root.theme.fontSmall
        }
        Item { Layout.fillHeight: true }
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "registerCancelButton"
                theme: root.theme
                text: qsTr("取消")
                enabled: root.form.state.registering !== true
                onClicked: root.form.closeRegister()
            }
            MeasurementButton {
                objectName: "registerConfirmButton"
                theme: root.theme
                text: qsTr("确认登记")
                highlighted: true
                enabled: root.form.registerConfirmEnabled
                onClicked: root.form.confirmRegister()
            }
        }
    }
}
