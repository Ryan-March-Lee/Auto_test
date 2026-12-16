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
    // 每次“另存为”都用新的 FileDialog 实例。QQuickAbstractDialog 对原生对话框
    // 会一直复用同一个 QPlatformDialogHelper；程序化取消后立刻再次打开时，上一次的
    // Windows 原生窗口尚未退出，qwindows.dll 会以 0xC0000005 中止（G3 桌面探针
    // 10/10 复现）。改为一次性实例并在关闭后销毁，新的请求就不会复用旧句柄。
    Component {
        id: saveDialogComponent
        FileDialog {
            objectName: "historySaveDialog"
            property int revision: -1
            fileMode: FileDialog.SaveFile
            onAccepted: {
                root.history.acceptExport(revision, selectedFile);
                root.dropSaveDialog();
            }
            onRejected: {
                root.history.cancelExport(revision);
                root.dropSaveDialog();
            }
        }
    }
    function dropSaveDialog() {
        const dialog = root.saveDialog;
        root.saveDialog = null;
        if (dialog === null)
            return;
        // 在对话框自身的 accepted/rejected 信号里不能直接删发送者；下一轮事件循环再销毁。
        // 窗口先关闭时对象随根项一同销毁，这里只吞掉对已失效对象的销毁请求。
        Qt.callLater(function () {
            try {
                dialog.destroy();
            } catch (error) {
                // 对象已随窗口销毁。
            }
        });
    }
    Connections {
        target: root.history
        function onExportRequested(revision, label, suffix, suggestedFile) {
            try {
                const stale = root.saveDialog;
                root.saveDialog = null;
                if (stale !== null)
                    Qt.callLater(function () { stale.destroy(); });
                const dialog = saveDialogComponent.createObject(root);
                if (dialog === null)
                    throw new Error("无法创建另存对话框");
                root.saveDialog = dialog;
                root.saveDialog.revision = revision;
                root.saveDialog.title = qsTr("另存 %1").arg(label);
                root.saveDialog.defaultSuffix = suffix;
                root.saveDialog.nameFilters = [label + " (*." + suffix + ")"];
                root.saveDialog.selectedFile = suggestedFile;
                root.saveDialog.open();
            } catch (error) {
                // 原生另存对话框没能打开时，把这次导出作废，让页面回到可操作状态。
                root.history.exportDialogFailed(revision);
            }
        }
        function onExportChanged() {
            if (!root.history.exportRevision && root.saveDialog !== null && root.saveDialog.visible)
                root.saveDialog.close();
        }
    }
}
