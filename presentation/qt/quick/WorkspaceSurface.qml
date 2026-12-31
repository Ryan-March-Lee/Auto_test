pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量工作台外壳：标题带 + 左栏（控制 / 续测准备）+ 右侧结果面 + 底部状态栏。
//
// 版面只回答三个问题：现在在哪一步（标题带里的步骤带）、现在能做什么（左栏唯一
// 主操作）、结果长什么样（右侧曲线面）。阶段导航从左栏搬到标题带，左栏因此整块
// 留给"操作"，结果面拿到全部剩余宽度——曲线是这一页唯一的主角。
//
// 底部状态栏常驻：最近一条消息与归档提示都落在这里，不再占用左栏。

Item {
    id: root
    required property var workspace
    required property var theme
    required property var wizard
    objectName: "measurementWorkspace"

    MeasurementDesign { id: design; theme: root.theme }

    readonly property bool visualization: root.workspace.stage === "visualization"
    readonly property var activeSession: root.visualization ? null : root.workspace.session
    readonly property string stage: root.workspace.stage
    readonly property int sidebarWidth: root.width >= 1080
        ? design.sidebarWidth : design.sidebarWidthCompact
    readonly property string archivalText: root.activeSession !== null
        ? root.activeSession.archivalBannerText : ""
    property bool unfinishedOpen: false

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        // ---- 标题带 ---------------------------------------------------------
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: design.headerHeight
            color: design.surface

            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: 1
                color: design.border
            }

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: design.space5
                anchors.rightMargin: design.space5
                spacing: design.space4

                Rectangle {
                    Layout.preferredWidth: 10
                    Layout.preferredHeight: 22
                    Layout.alignment: Qt.AlignVCenter
                    radius: 3
                    color: design.accent
                }
                Label {
                    objectName: "workspaceTitle"
                    text: qsTr("测量工作台")
                    color: design.text
                    font.pointSize: design.fontTitle
                    font.weight: Font.DemiBold
                    Layout.alignment: Qt.AlignVCenter
                }

                StageRail {
                    objectName: "measurementSidebarRail"
                    Layout.fillWidth: true
                    Layout.leftMargin: design.space4
                    Layout.rightMargin: design.space4
                    Layout.alignment: Qt.AlignVCenter
                    adapter: root.workspace.rail
                    theme: root.workspace.railTheme
                    orientation: Qt.Horizontal
                    showFrame: false
                    stageMinimumWidth: 132
                    badgeDiameter: 24
                }

                Loader {
                    Layout.alignment: Qt.AlignVCenter
                    active: root.workspace.badge !== null
                    sourceComponent: WorkspaceStatus { adapter: root.workspace.badge }
                }
                WorkspaceButton {
                    objectName: "cableLossReturn"
                    Layout.alignment: Qt.AlignVCenter
                    ds: design
                    size: "sm"
                    variant: "ghost"
                    text: qsTr("配置")
                    onClicked: root.workspace.returnToConfiguration()
                }
            }
        }

        // ---- 内容槽 ---------------------------------------------------------
        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true

            Rectangle {
                anchors.fill: parent
                color: design.canvas
            }

            Item {
                id: stageContent
                objectName: "measurementStageContent"
                width: parent.width
                height: parent.height

                RowLayout {
                    anchors.fill: parent
                    anchors.margins: design.space4
                    spacing: design.space4

                    // ================= 左栏：操作 =================
                    Flickable {
                        id: sidebarScroll
                        objectName: "measurementSidebar"
                        Layout.preferredWidth: root.sidebarWidth
                        Layout.minimumWidth: root.sidebarWidth
                        Layout.maximumWidth: root.sidebarWidth
                        Layout.fillHeight: true
                        clip: true
                        contentWidth: width
                        contentHeight: sidebarContent.height
                        boundsBehavior: Flickable.StopAtBounds
                        ScrollBar.vertical: ScrollBar {
                            policy: ScrollBar.AsNeeded
                            width: 8
                            padding: 2
                            contentItem: Rectangle {
                                radius: 4
                                color: design.borderStrong
                                opacity: 0.9
                            }
                        }

                        ColumnLayout {
                            id: sidebarContent
                            width: sidebarScroll.width
                            height: Math.max(sidebarScroll.height, sidebarContent.implicitHeight)
                            spacing: design.space3

                            MeasurementSurface {
                                objectName: "measurementControlSurface"
                                Layout.fillWidth: true
                                Layout.alignment: Qt.AlignTop
                                ds: design
                                title: root.visualization ? qsTr("结果浏览") : qsTr("测量控制")

                                Loader {
                                    Layout.fillWidth: true
                                    active: !root.visualization && root.activeSession !== null
                                    visible: active
                                    sourceComponent: MeasurementControls {
                                        Layout.fillWidth: true
                                        adapter: root.activeSession !== null
                                            ? root.activeSession.controls : null
                                        theme: root.theme
                                        progress: root.workspace.progress
                                        session: root.activeSession
                                        loadToolTip: root.activeSession !== null
                                            ? root.activeSession.loadToolTip : ""
                                        onUnfinishedRequested: root.unfinishedOpen = true
                                    }
                                }

                                Loader {
                                    Layout.fillWidth: true
                                    active: root.visualization
                                    visible: active
                                    sourceComponent: ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: design.space2

                                        HistoryActions {
                                            Layout.fillWidth: true
                                            ds: design
                                            adapter: root.workspace.history.historyActions
                                        }
                                        Label {
                                            objectName: "historyLoadedName"
                                            Layout.fillWidth: true
                                            visible: root.workspace.history.loadedName.length > 0
                                            text: root.workspace.history.loadedName
                                            textFormat: Text.PlainText
                                            elide: Text.ElideMiddle
                                            color: design.text
                                            font.pointSize: design.fontCaption
                                        }
                                        Label {
                                            objectName: "historyHint"
                                            Layout.fillWidth: true
                                            visible: text.length > 0
                                            text: !root.workspace.history.actionsEnabled
                                                  && !root.workspace.history.pickerOpen
                                                  && !root.workspace.history.exportRevision
                                                  ? qsTr("工作台忙碌，暂不能操作历史结果")
                                                  : root.workspace.history.loadedName.length > 0
                                                    && !root.workspace.history.reportAvailable
                                                    ? root.workspace.history.reportHint : ""
                                            textFormat: Text.PlainText
                                            wrapMode: Text.WrapAnywhere
                                            color: design.textSecondary
                                            font.pointSize: design.fontCaption
                                        }
                                        Label {
                                            objectName: "historyFeedback"
                                            Layout.fillWidth: true
                                            text: root.workspace.history.feedback
                                            visible: text.length > 0
                                            textFormat: Text.PlainText
                                            wrapMode: Text.WrapAnywhere
                                            color: design.textSecondary
                                            font.pointSize: design.fontCaption
                                        }
                                    }
                                }
                            }
                        }
                    }

                    // ================= 右侧：结果 =================
                    MeasurementSurface {
                        objectName: "measurementResultSurface"
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        ds: design
                        title: root.visualization ? qsTr("可视化结果") : qsTr("测量结果")

                        //: 结果面只在容器里占一块固定区域：四个阶段的组件各自 ``anchors.fill``，
                        //: 只有当前阶段是 active。放在 ColumnLayout 里直接当子项会让卸载中的
                        //: 实例（延迟销毁）继续占高度，把当前曲线面顶出窗口。
                        Item {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Loader {
                                anchors.fill: parent
                                active: root.stage === "cable_loss"
                                sourceComponent: MeasurementResults {
                                    session: root.workspace.cableLossSession
                                    theme: root.theme
                                    motionEnabled: root.wizard.motionEnabled
                                }
                            }
                            Loader {
                                anchors.fill: parent
                                active: root.stage === "driver_mapping"
                                sourceComponent: MeasurementResults {
                                    session: root.workspace.driverMappingSession
                                    theme: root.theme
                                    motionEnabled: root.wizard.motionEnabled
                                }
                            }
                            Loader {
                                anchors.fill: parent
                                active: root.stage === "amplifier"
                                sourceComponent: MeasurementResults {
                                    session: root.workspace.amplifierSession
                                    theme: root.theme
                                    motionEnabled: root.wizard.motionEnabled
                                }
                            }
                            Loader {
                                anchors.fill: parent
                                active: root.visualization
                                sourceComponent: HistoryWorkspace {
                                    history: root.workspace.history
                                    theme: root.theme
                                }
                            }
                        }
                    }
                }
            }
        }

        // ---- 状态栏 ---------------------------------------------------------
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: design.statusBarHeight
            color: design.surface

            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                height: 1
                color: design.border
            }

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: design.space5
                anchors.rightMargin: design.space5
                spacing: design.space3

                StatusLine {
                    Layout.fillWidth: true
                    opaqueBackground: false
                    adapter: root.workspace.status
                    theme: root.theme
                }

                Label {
                    objectName: "measurementArchival"
                    text: root.archivalText
                    textFormat: Text.PlainText
                    visible: text.length > 0
                    wrapMode: Text.Wrap
                    color: design.text
                    font.pointSize: design.fontCaption
                    Layout.maximumWidth: root.width * 0.4
                    leftPadding: design.space3
                    rightPadding: design.space3
                    topPadding: 4
                    bottomPadding: 4
                    background: Rectangle {
                        color: design.warningSoft
                        border.width: 1
                        border.color: design.warning
                        radius: design.radiusControl
                    }
                }
            }
        }
    }

    // ---- 未完成测量管理（模态）---------------------------------------------
    Popup {
        id: unfinishedDialog
        anchors.centerIn: Overlay.overlay
        width: Math.min(760, root.width - 64)
        height: Math.min(760, root.height - 96)
        modal: true
        focus: true
        padding: 0
        visible: root.unfinishedOpen
        closePolicy: Popup.CloseOnEscape
        onClosed: root.unfinishedOpen = false

        background: Rectangle {
            color: design.canvas
            radius: design.radiusCard
            border.width: 1
            border.color: design.border
        }

        contentItem: Flickable {
            id: dialogScroll
            clip: true
            contentWidth: width
            contentHeight: unfinishedPanel.implicitHeight + 2 * design.space4
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar {
                policy: ScrollBar.AsNeeded
                width: 8
                padding: 2
                contentItem: Rectangle {
                    radius: 4
                    color: design.borderStrong
                    opacity: 0.9
                }
            }

            UnfinishedMeasurements {
                id: unfinishedPanel
                width: dialogScroll.width
                y: design.space4
                resume: root.workspace.resumeSession
                theme: root.theme
                listSectionVisible: true
                startupBannerVisible: false
            }
        }
    }

    //: 阶段切换过渡：只动画进入的页（旧页立即隐藏），220ms 淡入 + 10px 轻移。
    ParallelAnimation {
        id: reveal
        objectName: "measurementStageReveal"
        NumberAnimation {
            target: stageContent
            property: "opacity"
            to: 1
            duration: design.motionRevealMs
            alwaysRunToEnd: true
            easing.type: Easing.OutCubic
        }
        NumberAnimation {
            target: stageContent
            property: "x"
            to: 0
            duration: design.motionRevealMs
            alwaysRunToEnd: true
            easing.type: Easing.OutCubic
        }
    }
    function finishReveal() {
        reveal.stop();
        stageContent.opacity = 1;
        stageContent.x = 0;
    }
    Connections {
        target: root.workspace
        function onChanged() {
            if (!root.workspace.canAnimate) root.finishReveal();
        }
        function onStageChanged(direction) {
            root.finishReveal();
            //: direction 约定与 workspace.py 一致：1 表示阶段序号增大（新页从右侧滑入），
            //: -1 表示回退（从左侧滑入）；0 是不位移的瞬时切换。
            if (direction !== 0 && root.visible) {
                stageContent.x = root.theme.motionSlidePx * direction;
                stageContent.opacity = 0;
                reveal.start();
            }
        }
    }
}
