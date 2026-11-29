pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

// 历史结果页：与 Widgets 入口“数据可视化”页同一版式。
//
// 左栏固定 288（与 Widgets 的 MEASUREMENT_LEFT_PANEL_WIDTH 同值）放结果浏览的三个动作与
// 反馈；右侧是“可视化结果”测量面：已加载文件名 + 当前频点，下面一张曲线。两块面都与其他
// 测量页共用 MeasurementSurface（白底、细边、14px 圆角、底部承托边）。
Item {
    id: root
    required property var history
    required property var theme
    property FileDialog saveDialog: null
    //: 与 Widgets 的 MEASUREMENT_LEFT_PANEL_WIDTH 同一宽度。
    readonly property int leftPanelWidth: 288

    RowLayout {
        anchors.fill: parent
        spacing: 12
        MeasurementSurface {
            Layout.minimumWidth: root.leftPanelWidth
            Layout.preferredWidth: root.leftPanelWidth
            Layout.maximumWidth: root.leftPanelWidth
            Layout.fillHeight: true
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
                    font.pointSize: root.theme.fontSmall
                }
                Label {
                    objectName: "historyFeedback"
                    Layout.fillWidth: true
                    text: root.history.feedback
                    visible: text.length > 0
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    color: root.theme.text_secondary
                    font.pointSize: root.theme.fontSmall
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
                        font.pointSize: root.theme.fontBody
                        color: root.theme.text
                    }
                    Label {
                        objectName: "historyFrequency"
                        text: root.history.frequencyText
                        font.pointSize: root.theme.fontSmall
                        color: root.theme.text_secondary
                    }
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
        contentItem: Rectangle {
            color: root.theme.canvas
            radius: root.theme.radiusSoft
            border.width: 1
            border.color: root.theme.border
            HistoryResults {
                anchors.fill: parent
                anchors.margins: 14
                adapter: root.history
                grouped: true
                theme: root.theme
            }
        }
    }
    FileDialog {
        id: saveDialog
        objectName: "historySaveDialog"
        property int revision: -1
        fileMode: FileDialog.SaveFile
        onAccepted: root.history.acceptExport(saveDialog.revision, saveDialog.selectedFile)
        onRejected: root.history.cancelExport(saveDialog.revision)
    }
    Connections {
        target: root.history
        function onExportRequested(revision, label, suffix, suggestedFile) {
            try {
                saveDialog.revision = revision;
                saveDialog.title = qsTr("另存 %1").arg(label);
                saveDialog.defaultSuffix = suffix;
                saveDialog.nameFilters = [label + " (*." + suffix + ")"];
                saveDialog.selectedFile = suggestedFile;
                saveDialog.open();
            } catch (error) {
                // 原生另存对话框没能打开时，把这次导出作废，让页面回到可操作状态。
                root.history.exportDialogFailed(revision);
            }
        }
        function onExportChanged() {
            if (!root.history.exportRevision && saveDialog.visible)
                saveDialog.close();
        }
    }
}
