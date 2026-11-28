pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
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
            MeasurementButton {
                objectName: "historyOpenReport"
                Layout.fillWidth: true
                theme: root.theme
                text: qsTr("打开测试报告")
                enabled: root.history.loadedName.length > 0
                onClicked: root.history.openReport()
            }
            MeasurementButton {
                objectName: "historySaveAs"
                Layout.fillWidth: true
                theme: root.theme
                text: qsTr("另存为…")
                enabled: root.history.loadedName.length > 0
                onClicked: exportMenu.open()
                Menu {
                    id: exportMenu
                    MenuItem { text: qsTr("JSON…"); onTriggered: root.history.requestExport("json") }
                    MenuItem { text: qsTr("CSV…"); onTriggered: root.history.requestExport("csv") }
                    MenuItem { text: qsTr("测试报告副本"); onTriggered: root.history.requestExport("report") }
                }
            }
            Label {
                objectName: "historyFeedback"
                Layout.fillWidth: true
                text: root.history.feedback
                visible: text.length > 0
                textFormat: Text.PlainText
                wrapMode: Text.WrapAnywhere
                color: root.theme.text_secondary
            }
        }
        ColumnLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            RowLayout {
                Layout.fillWidth: true
                Layout.minimumHeight: loadedName.implicitHeight
                Label {
                    id: loadedName
                    objectName: "historyLoadedName"
                    Layout.fillWidth: true
                    elide: Text.ElideMiddle
                    textFormat: Text.PlainText
                    text: root.history.loadedName || qsTr("未加载历史结果")
                }
                Label { objectName: "historyFrequency"; text: root.history.frequencyText }
            }
            Loader {
                Layout.fillWidth: true
                Layout.fillHeight: true
                active: root.history.loadedName.length > 0
                sourceComponent: PlotFrame {
                    adapter: root.history.plot.adapter
                    plot: root.history.plot
                    theme: root.theme
                    frequencyNavigation: true
                }
            }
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
    FileDialog {
        id: saveDialog
        objectName: "historySaveDialog"
        fileMode: FileDialog.SaveFile
        onAccepted: root.history.acceptExport(selectedFile)
        onRejected: root.history.cancelExport()
    }
    Connections {
        target: root.history
        function onExportRequested(label, suffix, suggestedFile) {
            saveDialog.title = qsTr("另存 %1").arg(label);
            saveDialog.defaultSuffix = suffix;
            saveDialog.nameFilters = [label + " (*." + suffix + ")"];
            saveDialog.selectedFile = suggestedFile;
            saveDialog.open();
        }
    }
}
