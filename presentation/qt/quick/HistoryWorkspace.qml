pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

// 历史结果页：与 Widgets 入口“数据可视化”页同一版式。
//
// 左栏固定 288（与 Widgets 的 MEASUREMENT_LEFT_PANEL_WIDTH 同值）放结果浏览的三个动作与
// 频点浏览；左栏动作直接复用 Widgets 同款 HistoryActions.qml，频点浏览与上一页/下一页
// 由该组件的适配器提供，因此两端关键矩形同源。右侧是“可视化结果”测量面：已加载频点带
// + 双端共用的 PlotFrame 曲线面。两块面都与其他测量页共用 MeasurementSurface（白底、
// 细边、14px 圆角、底部承托边），与 Widgets 的 build_surface 逐像素同源。
Item {
    id: root
    objectName: "historyWorkspace"
    required property var history
    required property var theme
    property FileDialog saveDialog: null
    //: 与 Widgets 的 MEASUREMENT_LEFT_PANEL_WIDTH 同一宽度。
    readonly property int leftPanelWidth: 288
    readonly property bool loaded: root.history.loadedName.length > 0

    RowLayout {
        anchors.fill: parent
        spacing: 12
        ColumnLayout {
            objectName: "historyLeftPanel"
            Layout.minimumWidth: root.leftPanelWidth
            Layout.preferredWidth: root.leftPanelWidth
            Layout.maximumWidth: root.leftPanelWidth
            Layout.fillHeight: true
            Layout.alignment: Qt.AlignTop
            spacing: 8
            MeasurementSurface {
                objectName: "historyLeftSurface"
                Layout.fillWidth: true
                Layout.fillHeight: false
                measurementInsets: true
                theme: root.theme
                title: qsTr("结果浏览")
                HistoryActions {
                    objectName: "historyActions"
                    Layout.fillWidth: true
                    adapter: root.history.historyActions
                }
            }
            //: 文件名、忙碌/报告缺失提示与反馈放在控制面下方的留白里；Widgets 基线
            //: 这一区域没有文字，因此不参与关键矩形对照，只在业务事实上核对。
            Label {
                objectName: "historyLoadedName"
                Layout.fillWidth: true
                visible: root.loaded
                text: root.history.loadedName
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                color: root.theme.text
                font.pointSize: root.theme.fontBody
            }
            Label {
                objectName: "historyHint"
                Layout.fillWidth: true
                visible: text.length > 0
                text: !root.history.actionsEnabled && !root.history.pickerOpen && !root.history.exportRevision
                      ? qsTr("工作台忙碌，暂不能操作历史结果")
                      : root.loaded && !root.history.reportAvailable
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
            Item { Layout.fillHeight: true }
        }
        MeasurementSurface {
            objectName: "historyResultsSurface"
            Layout.fillWidth: true
            Layout.fillHeight: true
            measurementInsets: true
            theme: root.theme
            title: qsTr("可视化结果")
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: 0
                //: 与 Widgets 的 FrequencyFilmstrip 同高：有频点时 30px + 10px 间隔，
                //: 空态完全收起，曲线面从与 Widgets 相同的位置开始。
                Item {
                    objectName: "historyFrequencyStrip"
                    Layout.fillWidth: true
                    Layout.preferredHeight: root.loaded ? 30 : 0
                    Layout.maximumHeight: root.loaded ? 30 : 0
                    Layout.bottomMargin: root.loaded ? 10 : 0
                    visible: root.loaded
                    clip: true
                    FrequencyStrip {
                        anchors.fill: parent
                        anchors.topMargin: 4
                        anchors.bottomMargin: 4
                        theme: root.theme
                        frequencies: root.history.plot.adapter.frequencies
                        selectedIndex: root.history.plot.adapter.frequencyIndex
                        onFrequencySelected: frequency => root.history.plot.adapter.selectFrequency(frequency)
                    }
                }
                PlotFrame {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    adapter: root.history.plot.adapter
                    plot: root.history.plot
                    theme: root.theme
                    frequencyNavigation: false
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
