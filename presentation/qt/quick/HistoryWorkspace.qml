pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

// 数据可视化的右侧结果面：频点带 + 曲线面，以及结果选择与另存对话框。
//
// 结果浏览的三个动作与频点翻页在左栏的"结果浏览"卡片里（HistoryActions），本组件
// 只负责曲线区与它自己的弹层：选择测试结果的对话框与"另存为"对话框。

Item {
    id: root
    objectName: "historyWorkspace"
    required property var history
    required property var theme
    property FileDialog saveDialog: null
    readonly property bool loaded: root.history.loadedName.length > 0

    MeasurementDesign { id: design; theme: root.theme }

    ColumnLayout {
        anchors.fill: parent
        spacing: design.space2

        PlotFrame {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 160
            adapter: root.history.plot.adapter
            plot: root.history.plot
            theme: root.theme
            frequencyNavigation: true
            zoomControls: true
            followControls: false
        }
    }

    Popup {
        objectName: "independentHistoryPicker"
        anchors.centerIn: Overlay.overlay
        //: 结果面比整窗窄得多，选择器按窗口取尺寸，列表因此仍有足够宽度与行数。
        width: Math.min(760, (Overlay.overlay ? Overlay.overlay.width : root.width) - 48)
        height: Math.min(520, (Overlay.overlay ? Overlay.overlay.height : root.height) - 64)
        modal: true
        focus: true
        padding: 0
        visible: root.history.pickerOpen
        closePolicy: Popup.CloseOnEscape
        onClosed: root.history.cancel()
        background: Rectangle {
            color: design.surface
            radius: design.radiusCard
            border.width: 1
            border.color: design.border
        }
        contentItem: HistoryResults {
            anchors.fill: parent
            anchors.margins: design.space4
            adapter: root.history
            grouped: true
            ds: design
        }
    }

    // 每次"另存为"都用新的 FileDialog 实例。QQuickAbstractDialog 对原生对话框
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
