import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Item {
    id: root
    required property var history
    required property var theme

    RowLayout {
        anchors.fill: parent
        ColumnLayout {
            Layout.preferredWidth: 260
            Layout.alignment: Qt.AlignTop
            MeasurementButton {
                objectName: "historyChoose"
                Layout.fillWidth: true
                theme: root.theme
                text: qsTr("加载历史结果")
                onClicked: root.history.openPicker()
            }
        }
        Label {
            objectName: "historyLoadedName"
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            wrapMode: Text.WrapAnywhere
            textFormat: Text.PlainText
            text: root.history.loadedName || qsTr("未加载历史结果")
        }
    }
    Popup {
        objectName: "independentHistoryPicker"
        anchors.centerIn: Overlay.overlay
        width: Math.min(760, root.width)
        height: Math.min(480, root.height)
        modal: true
        focus: true
        visible: root.history.pickerOpen
        closePolicy: Popup.CloseOnEscape
        onClosed: root.history.cancel()
        contentItem: HistoryResults { adapter: root.history; grouped: true }
    }
}
