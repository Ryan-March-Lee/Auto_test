pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Dialogs

// 统一「加载数据」选择器：当前模式、当前阶段的完整结果、校准输入与未完成任务。
//
// 两类来源用两段小标题分开：完整结果与校准输入是"读一份已经测完的东西"，未完成
// 测量是"接着测"。选项本身仍由 Python 端按当次打开的上下文构造，QML 只负责呈现。

Item {
    id: root
    required property var adapter
    required property var ds
    property string title: ""

    Connections {
        target: root.adapter
        function onRequested(title, directory) { root.open(title, directory); }
    }

    Dialog {
        id: loadSelector
        objectName: "loadDataSelectorDialog"
        anchors.centerIn: Overlay.overlay
        width: Math.min(520, (Overlay.overlay ? Overlay.overlay.width : 640) - 48)
        modal: true
        focus: true
        padding: 0
        title: root.adapter.selectorTitle
        visible: root.adapter.selectorOpen
        onRejected: root.adapter.closeSelector()
        background: Rectangle {
            color: root.ds.surface
            radius: root.ds.radiusCard
            border.width: 1
            border.color: root.ds.border
        }
        header: Label {
            text: loadSelector.title
            visible: loadSelector.title.length > 0
            color: root.ds.text
            font.pointSize: root.ds.fontSection
            font.weight: Font.DemiBold
            padding: root.ds.space4
            bottomPadding: 0
        }
        contentItem: ColumnLayout {
            spacing: root.ds.space2

            Label {
                Layout.fillWidth: true
                Layout.leftMargin: root.ds.space4
                Layout.rightMargin: root.ds.space4
                text: qsTr("完整结果 / 校准输入")
                color: root.ds.textMuted
                font.pointSize: root.ds.fontCaption
                font.weight: Font.DemiBold
            }
            Repeater {
                model: root.adapter.selectorOptions
                delegate: WorkspaceButton {
                    required property var modelData
                    Layout.fillWidth: true
                    Layout.leftMargin: root.ds.space4
                    Layout.rightMargin: root.ds.space4
                    ds: root.ds
                    size: "md"
                    //: 标签本身已写明用途（"完整结果" / "校准输入：…"），不再重复追加用途后缀。
                    text: modelData.label
                    onClicked: root.adapter.selectOption(modelData.key)
                }
            }

            Label {
                Layout.fillWidth: true
                Layout.leftMargin: root.ds.space4
                Layout.rightMargin: root.ds.space4
                Layout.topMargin: root.ds.space2
                visible: root.adapter.selectorUnfinished.length > 0
                text: qsTr("未完成测量（当前阶段）")
                color: root.ds.textMuted
                font.pointSize: root.ds.fontCaption
                font.weight: Font.DemiBold
            }
            Repeater {
                model: root.adapter.selectorUnfinished
                delegate: WorkspaceButton {
                    required property var modelData
                    Layout.fillWidth: true
                    Layout.leftMargin: root.ds.space4
                    Layout.rightMargin: root.ds.space4
                    ds: root.ds
                    size: "md"
                    //: 名称、进度、中断原因之间用间隔号连接，缺的字段不留空隙。
                    text: [modelData.name || modelData.stageTaskId,
                        modelData.progressText, modelData.interruptionReason]
                        .filter(part => part && String(part).length > 0)
                        .join("  ·  ")
                    onClicked: root.adapter.selectUnfinished(modelData.stageTaskId)
                }
            }

            Label {
                Layout.fillWidth: true
                Layout.leftMargin: root.ds.space4
                Layout.rightMargin: root.ds.space4
                visible: root.adapter.selectorOptions.length === 0
                    && root.adapter.selectorUnfinished.length === 0
                text: qsTr("当前没有可加载的完整结果或未完成测量任务")
                color: root.ds.textSecondary
                font.pointSize: root.ds.fontBody
                wrapMode: Text.Wrap
            }

            RowLayout {
                Layout.fillWidth: true
                Layout.margins: root.ds.space4
                Layout.topMargin: root.ds.space3
                Item { Layout.fillWidth: true }
                WorkspaceButton {
                    objectName: "cancelLoadSelectorButton"
                    ds: root.ds
                    size: "sm"
                    variant: "ghost"
                    text: qsTr("取消")
                    onClicked: root.adapter.closeSelector()
                }
            }
        }
    }

    FileDialog {
        id: picker
        title: root.title
        fileMode: FileDialog.OpenFile
        nameFilters: ["JSON 文件 (*.json)"]
        onAccepted: root.adapter.selectedFile(selectedFile)
        onRejected: root.adapter.cancel()
    }

    function open(title, directory) {
        root.title = title
        picker.currentFolder = directory
        picker.open()
    }
}
