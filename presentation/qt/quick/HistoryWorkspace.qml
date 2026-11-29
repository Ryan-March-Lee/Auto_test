pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

Item {
    id: root
    required property var history
    required property var theme
    property FileDialog saveDialog: null

    RowLayout {
        anchors.fill: parent
        MeasurementSurface {
            Layout.minimumWidth: 288
            Layout.preferredWidth: 288
            Layout.maximumWidth: 288
            Layout.alignment: Qt.AlignTop
            theme: root.theme
            title: qsTr("结果浏览")
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 8
                MeasurementButton {
                    objectName: "historyChoose"
                    Layout.fillWidth: true
                    theme: root.theme
                    text: qsTr("加载历史结果")
                    enabled: root.history.actionsEnabled
                    onClicked: root.history.openPicker()
                }
                MeasurementButton {
                    objectName: "historyOpenReport"
                    Layout.fillWidth: true
                    theme: root.theme
                    text: qsTr("打开测试报告")
                    enabled: root.history.actionsEnabled && root.history.reportAvailable
                    onClicked: root.history.openReport()
                }
                MeasurementButton {
                    objectName: "historySaveAs"
                    Layout.fillWidth: true
                    theme: root.theme
                    text: qsTr("另存为…")
                    enabled: root.history.actionsEnabled && root.history.loadedName.length > 0
                    onClicked: exportMenu.open()
                    Menu {
                        id: exportMenu
                        MenuItem {
                            objectName: "historyExportJson"
                            text: qsTr("JSON…")
                            onTriggered: root.history.requestExport("json")
                        }
                        MenuItem {
                            objectName: "historyExportCsv"
                            text: qsTr("CSV…")
                            enabled: root.history.supportsDetailedExport
                            onTriggered: root.history.requestExport("csv")
                        }
                        MenuItem {
                            objectName: "historyExportReport"
                            text: qsTr("测试报告副本")
                            enabled: root.history.supportsDetailedExport
                            onTriggered: root.history.requestExport("report")
                        }
                    }
                }
                Label {
                    Layout.fillWidth: true
                    visible: text.length > 0
                    text: !root.history.actionsEnabled && !root.history.pickerOpen && !root.history.exportRevision
                          ? qsTr("工作台忙碌，暂不能操作历史结果")
                          : root.history.loadedName.length > 0 && !root.history.reportAvailable
                            ? root.history.reportHint : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    color: root.theme.text_secondary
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
        }
        MeasurementSurface {
            Layout.fillWidth: true
            Layout.fillHeight: true
            theme: root.theme
            title: qsTr("可视化结果")
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: 10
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
    Component {
        id: saveDialogComponent
        FileDialog {
            id: dialog
            required property int revision
            objectName: "historySaveDialog"
            fileMode: FileDialog.SaveFile
            onAccepted: root.history.acceptExport(dialog.revision, dialog.selectedFile)
            onRejected: root.history.cancelExport(dialog.revision)
        }
    }
    Connections {
        target: root.history
        function onExportRequested(revision, label, suffix, suggestedFile) {
            root.saveDialog = saveDialogComponent.createObject(root, {
                revision: revision,
                title: qsTr("另存 %1").arg(label),
                defaultSuffix: suffix,
                nameFilters: [label + " (*." + suffix + ")"],
                selectedFile: suggestedFile
            });
            if (root.saveDialog)
                root.saveDialog.open();
            else
                root.history.exportDialogFailed(revision);
        }
        function onExportChanged() {
            if (!root.history.exportRevision && root.saveDialog) {
                const dialog = root.saveDialog;
                root.saveDialog = null;
                dialog.close();
                dialog.destroy();
            }
        }
    }
}
