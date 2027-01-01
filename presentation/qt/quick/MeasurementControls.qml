pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量控制：一页只有一枚主操作，其余动作都退到它下面。
//
// 阅读顺序即操作顺序：当前状态 → 主按钮（开始 / 继续测量）→ 测量进行中才出现的
// 停止 → 运行进度 → 次要动作（加载数据 / 查看连接图 / 未完成测量）。
//
// 旧的 2×2 按钮网格把四个动作摆成同等分量，读者要自己判断"现在该点哪个"；这里
// 把「开始 / 继续测量」做成唯一的主操作，停止只在测量进行中出现，其余降为次要。

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property string loadToolTip: ""
    //: 运行进度由外壳传入（工作台级适配器）；单独挂载本组件时为空，不画进度块。
    property var progress: null
    //: 当前阶段会话：只用于续测准备（逐页的加载标记与详情）；为空时不显示该段。
    property var session: null
    readonly property var resumeSession: root.adapter && root.adapter.resumeSession
        ? root.adapter.resumeSession : null
    readonly property bool hasUnfinished: root.resumeSession !== null
        && root.resumeSession.items !== undefined
        && root.resumeSession.items.length > 0

    signal unfinishedRequested()

    MeasurementDesign { id: design; theme: root.theme }

    spacing: design.space3

    // ---- 当前状态 -----------------------------------------------------------
    RowLayout {
        Layout.fillWidth: true
        spacing: design.space2

        Rectangle {
            Layout.preferredWidth: 8
            Layout.preferredHeight: 8
            Layout.alignment: Qt.AlignVCenter
            radius: 4
            color: root.adapter.canStop ? design.accent
                : root.adapter.canStart ? design.success : design.borderStrong
        }
        Label {
            objectName: "cableMeasurementStatus"
            Layout.fillWidth: true
            text: root.adapter.statusText
            textFormat: Text.PlainText
            color: design.text
            font.pointSize: design.fontBody
            wrapMode: Text.Wrap
        }
    }

    // ---- 唯一主操作 ---------------------------------------------------------
    WorkspaceButton {
        objectName: "startCableLoss"
        Layout.fillWidth: true
        ds: design
        size: "lg"
        variant: "primary"
        text: root.adapter.startText
        enabled: root.adapter.canStart
        onClicked: root.adapter.request("start")
    }

    //: 停止只在测量进行中出现：空闲时它不是一个"灰着的按钮"，而是不存在。
    WorkspaceButton {
        objectName: "stopCableLoss"
        Layout.fillWidth: true
        ds: design
        size: "md"
        variant: "stop"
        text: root.adapter.stopText
        visible: root.adapter.canStop
        enabled: root.adapter.canStop
        onClicked: root.adapter.request("stop")
    }

    // ---- 终态安全阻断：显式清理确认后才允许解除 ----------------------------
    Rectangle {
        objectName: "terminalSettlementBlock"
        Layout.fillWidth: true
        visible: root.session !== null && root.session.terminalBlocked === true
        radius: design.radiusControl
        color: design.surfaceSunken
        border.width: 1
        border.color: design.danger
        implicitHeight: blockColumn.implicitHeight + 2 * design.space3

        ColumnLayout {
            id: blockColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: design.space3
            spacing: design.space2

            Label {
                objectName: "terminalSettlementBlockMessage"
                Layout.fillWidth: true
                text: root.session ? root.session.terminalBlockMessage : ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: design.text
                font.pointSize: design.fontCaption
            }
            WorkspaceButton {
                objectName: "retryTerminalCleanupButton"
                Layout.fillWidth: true
                ds: design
                size: "sm"
                variant: "secondary"
                text: qsTr("重试清理并解除阻断")
                enabled: root.session !== null && root.session.terminalBlocked === true
                onClicked: root.session.retry_terminal_cleanup()
            }
        }
    }

    // ---- 运行进度 -----------------------------------------------------------
    ColumnLayout {
        Layout.fillWidth: true
        visible: root.progress !== null && root.progress.active
        spacing: design.space1

        RowLayout {
            Layout.fillWidth: true
            spacing: design.space2
            Label {
                Layout.fillWidth: true
                text: qsTr("运行进度")
                color: design.textSecondary
                font.pointSize: design.fontCaption
            }
            Label {
                objectName: "measurementProgressValue"
                text: root.progress ? root.progress.progress + "%" : "—"
                color: design.accentText
                font.pointSize: design.fontBody
                font.weight: Font.DemiBold
            }
        }
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 6
            radius: 3
            color: design.surfaceSunken
            Rectangle {
                height: parent.height
                radius: parent.radius
                width: parent.width * (root.progress ? root.progress.progress : 0) / 100
                color: design.accent
            }
        }
    }

    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 1
        color: design.hairline
    }

    // ---- 次要动作 -----------------------------------------------------------
    RowLayout {
        Layout.fillWidth: true
        spacing: design.space2

        WorkspaceButton {
            objectName: "loadCableLoss"
            Layout.fillWidth: true
            ds: design
            size: "sm"
            text: root.adapter.loadText
            readonly property string loadTip: root.loadToolTip
            tip: loadTip
            enabled: root.adapter.canLoad
            onClicked: root.adapter.request("load")
        }
        WorkspaceButton {
            objectName: "viewCableDiagram"
            Layout.fillWidth: true
            ds: design
            size: "sm"
            text: root.adapter.diagramText
            onClicked: root.adapter.request("diagram")
        }
    }

    WorkspaceButton {
        objectName: "openUnfinishedButton"
        Layout.fillWidth: true
        ds: design
        size: "sm"
        variant: "ghost"
        visible: root.hasUnfinished
        text: qsTr("未完成测量（%1）").arg(root.resumeSession ? root.resumeSession.items.length : 0)
        onClicked: root.unfinishedRequested()
    }

    // ---- 续测准备：加载了未完成任务时出现，与主按钮同住一张卡 -----------------
    ResumeTaskPanel {
        Layout.fillWidth: true
        session: root.session
        theme: root.theme
    }

    // ---- 启动只读提示：只提示有存档可看，绝不自动加载或续测 -------------------
    Rectangle {
        Layout.fillWidth: true
        visible: root.resumeSession !== null && root.resumeSession.startupPromptVisible
        radius: design.radiusControl
        color: design.surfaceSunken
        border.width: 1
        border.color: design.accentBorder
        implicitHeight: noticeColumn.implicitHeight + 2 * design.space3

        ColumnLayout {
            id: noticeColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: design.space3
            spacing: design.space2

            Label {
                objectName: "workspaceStartupPromptText"
                Layout.fillWidth: true
                text: root.resumeSession ? root.resumeSession.startupPrompt : ""
                wrapMode: Text.Wrap
                color: design.textSecondary
                font.pointSize: design.fontCaption
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: design.space2
                WorkspaceButton {
                    objectName: "workspaceStartupViewButton"
                    ds: design
                    size: "sm"
                    text: qsTr("查看存档")
                    onClicked: {
                        root.resumeSession.viewStartupArchive();
                        root.adapter.request("load");
                    }
                }
                WorkspaceButton {
                    objectName: "workspaceStartupDismissButton"
                    ds: design
                    size: "sm"
                    variant: "ghost"
                    text: qsTr("暂不处理")
                    onClicked: root.resumeSession.dismissStartupPrompt()
                }
                Item { Layout.fillWidth: true }
            }
        }
    }
}
