pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量工作台外壳：标题带 + 进度发丝线 + 左侧栏（阶段导航 / 控制 / 进度 / 最近状态）
// + 右侧结果面。
//
// 阶段导航从顶栏搬到左侧栏：顶栏只保留工作台标题、模式徽标与“配置”入口，阶段条改为
// 纵向列表（StageRail 的 orientation 为 Qt.Vertical），横向的空卡片因此变成一条
// 有内容的导航脊。左栏固定 352px 且本身可滚动：窗口高时阶段行把剩余高度分完、
// 不出现滚动条；窗口矮时（如 800×500 的屏幕）所有卡片仍可滚动到达，关键动作按钮
// 始终留在窗口内。右侧是结果面。阶段切换沿用 220ms 淡入 + 10px 轻移。
ColumnLayout {
    id: root
    required property var workspace
    required property var theme
    required property var wizard
    objectName: "measurementWorkspace"
    spacing: 0

    //: 左侧栏宽度：导航 + 控制面 + 状态面板共用一条固定宽度，切页时整栏不横向跳动。
    //: 窄窗口（800×500 一类的小屏）收窄到 300，结果面因此不会被侧栏挤没。
    readonly property int sidebarWidth: root.width >= 1080 ? 352 : 300
    readonly property bool visualization: root.workspace.stage === "visualization"
    //: 当前阶段的测量会话；数据可视化页没有测量会话（只浏览历史结果）。
    readonly property var activeSession: root.visualization ? null : root.workspace.session
    readonly property string stage: root.workspace.stage
    readonly property string archivalText:
        root.activeSession !== null ? root.activeSession.archivalBannerText : ""

    // ---- 标题带 ---------------------------------------------------------------
    WorkspaceTopBar {
        Layout.fillWidth: true
        theme: root.theme
        title: qsTr("测量工作台")
        badgeAdapter: root.workspace.badge
        //: 阶段导航已在侧栏，顶栏只留模式徽标与“配置”入口。
        motionVisible: false
        configVisible: true
        configEnabled: true
        onConfigureRequested: root.workspace.returnToConfiguration()
    }
    WorkspaceProgress {
        Layout.fillWidth: true
        adapter: root.workspace.progress
    }

    // ---- 内容槽 -------------------------------------------------------------
    Item {
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true

        Rectangle {
            anchors.fill: parent
            color: root.theme.canvas
        }

        Item {
            id: stageContent
            objectName: "measurementStageContent"
            width: parent.width
            height: parent.height

            RowLayout {
                anchors.fill: parent
                spacing: 0

                // ================= 左侧栏 =================
                Flickable {
                    id: sidebarScroll
                    objectName: "measurementSidebar"
                    Layout.preferredWidth: root.sidebarWidth
                    Layout.minimumWidth: root.sidebarWidth
                    Layout.maximumWidth: root.sidebarWidth
                    Layout.fillHeight: true
                    Layout.topMargin: 4
                    Layout.bottomMargin: 12
                    Layout.leftMargin: 16
                    Layout.rightMargin: 12
                    clip: true
                    contentWidth: width
                    contentHeight: sidebarContent.height
                    boundsBehavior: Flickable.StopAtBounds
                    ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

                    ColumnLayout {
                        id: sidebarContent
                        width: sidebarScroll.width
                        //: 至少撑满视口，阶段行因此能把剩余高度分完；内容更高时再滚动。
                        height: Math.max(sidebarScroll.height, sidebarContent.implicitHeight)
                        spacing: 12

                        //: 阶段导航：纵向列表，随窗口高度伸展，行高由版面自己分配。
                        MeasurementSurface {
                            objectName: "measurementStageSurface"
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Layout.minimumHeight: 196
                            measurementInsets: true
                            theme: root.theme
                            title: qsTr("测量阶段")
                            StageRail {
                                objectName: "measurementSidebarRail"
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                adapter: root.workspace.rail
                                theme: root.workspace.railTheme
                                orientation: Qt.Vertical
                                showFrame: false
                                stageMinimumHeight: 28
                                stageGap: 8
                                badgeDiameter: 28
                            }
                        }

                        //: 当页控制面：三个阶段共用一个测量控制面，数据可视化页换成结果浏览。
                        MeasurementSurface {
                            objectName: "measurementControlSurface"
                            Layout.fillWidth: true
                            measurementInsets: true
                            theme: root.theme
                            title: root.visualization ? qsTr("结果浏览") : qsTr("测量控制")
                            Loader {
                                Layout.fillWidth: true
                                active: !root.visualization && root.activeSession !== null
                                visible: active
                                sourceComponent: MeasurementControls {
                                    Layout.fillWidth: true
                                    adapter: root.activeSession !== null ? root.activeSession.controls : null
                                    theme: root.theme
                                    loadToolTip: root.activeSession !== null ? root.activeSession.loadToolTip : ""
                                }
                            }
                            Loader {
                                Layout.fillWidth: true
                                active: root.visualization
                                visible: active
                                sourceComponent: ColumnLayout {
                                    Layout.fillWidth: true
                                    spacing: 8
                                    HistoryActions {
                                        Layout.fillWidth: true
                                        theme: root.theme
                                        adapter: root.workspace.history.historyActions
                                    }
                                    Label {
                                        objectName: "historyLoadedName"
                                        Layout.fillWidth: true
                                        visible: root.workspace.history.loadedName.length > 0
                                        text: root.workspace.history.loadedName
                                        textFormat: Text.PlainText
                                        elide: Text.ElideMiddle
                                        color: root.theme.text
                                        font.pointSize: root.theme.fontUiSmall
                                    }
                                    Label {
                                        objectName: "historyHint"
                                        Layout.fillWidth: true
                                        visible: text.length > 0
                                        text: !root.workspace.history.actionsEnabled && !root.workspace.history.pickerOpen
                                              && !root.workspace.history.exportRevision
                                              ? qsTr("工作台忙碌，暂不能操作历史结果")
                                              : root.workspace.history.loadedName.length > 0
                                                && !root.workspace.history.reportAvailable
                                                ? root.workspace.history.reportHint : ""
                                        textFormat: Text.PlainText
                                        wrapMode: Text.WrapAnywhere
                                        color: root.theme.text_secondary
                                        font.pointSize: root.theme.fontUiSmall
                                    }
                                    Label {
                                        objectName: "historyFeedback"
                                        Layout.fillWidth: true
                                        text: root.workspace.history.feedback
                                        visible: text.length > 0
                                        textFormat: Text.PlainText
                                        wrapMode: Text.WrapAnywhere
                                        color: root.theme.text_secondary
                                        font.pointSize: root.theme.fontUiSmall
                                    }
                                }
                            }
                        }

                        //: 归档提示：浅暖底 + 警示边，只在有归档结果时出现。
                        Label {
                            objectName: "measurementArchival"
                            Layout.fillWidth: true
                            text: root.archivalText
                            textFormat: Text.PlainText
                            visible: text.length > 0
                            wrapMode: Text.Wrap
                            color: root.theme.text
                            font.pointSize: root.theme.fontUiSmall
                            leftPadding: 13
                            rightPadding: 13
                            topPadding: 9
                            bottomPadding: 9
                            background: Rectangle {
                                color: root.theme.warning_soft
                                border.width: 1
                                border.color: root.theme.warning
                                radius: 10
                            }
                        }

                        //: 运行进度：把顶栏那根发丝线换成有数字的进度卡。
                        MeasurementSurface {
                            objectName: "measurementProgressSurface"
                            Layout.fillWidth: true
                            measurementInsets: true
                            theme: root.theme
                            title: qsTr("运行进度")
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 10
                                Label {
                                    objectName: "measurementProgressValue"
                                    text: root.workspace.progress.active
                                        ? root.workspace.progress.progress + "%" : "—"
                                    color: root.workspace.progress.active
                                        ? root.theme.primary_pressed : root.theme.text_muted
                                    font.pointSize: root.theme.fontUiTitle
                                    font.weight: Font.DemiBold
                                }
                                Item { Layout.fillWidth: true }
                                Label {
                                    objectName: "measurementProgressState"
                                    text: root.workspace.progress.active
                                        ? qsTr("测量进行中") : qsTr("空闲")
                                    color: root.theme.text_secondary
                                    font.pointSize: root.theme.fontUiSmall
                                    Layout.alignment: Qt.AlignVCenter
                                }
                            }
                            Rectangle {
                                Layout.fillWidth: true
                                Layout.preferredHeight: 8
                                radius: 4
                                color: root.workspace.progress.active
                                    ? root.workspace.progress.track : root.theme.surface_sunken
                                Rectangle {
                                    height: parent.height
                                    radius: parent.radius
                                    width: parent.width * root.workspace.progress.progress / 100
                                    color: root.workspace.progress.fill
                                    visible: root.workspace.progress.active
                                }
                            }
                        }

                        //: 最近状态：侧栏最后一行。
                        Item {
                            objectName: "measurementStatusPanel"
                            Layout.fillWidth: true
                            Layout.preferredHeight: 36
                            Layout.minimumHeight: 36
                            StatusLine {
                                anchors.fill: parent
                                anchors.topMargin: 4
                                anchors.bottomMargin: 4
                                opaqueBackground: false
                                adapter: root.workspace.status
                                theme: root.theme
                            }
                        }
                    }
                }

                //: 侧栏与结果面的 1px 分隔线：两栏因此看起来是两块面板。
                Rectangle {
                    objectName: "measurementPaneDivider"
                    Layout.preferredWidth: 1
                    Layout.fillHeight: true
                    Layout.topMargin: 4
                    Layout.bottomMargin: 12
                    color: root.theme.border
                }

                // ================= 结果面 =================
                MeasurementSurface {
                    objectName: "measurementResultSurface"
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.topMargin: 4
                    Layout.bottomMargin: 12
                    Layout.rightMargin: 12
                    measurementInsets: true
                    title: root.visualization ? qsTr("可视化结果") : qsTr("测量结果")
                    theme: root.theme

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

    //: 阶段切换过渡：只动画进入的页（旧页立即隐藏），220ms 淡入 + 10px 轻移。
    ParallelAnimation {
        id: reveal
        objectName: "measurementStageReveal"
        NumberAnimation {
            target: stageContent
            property: "opacity"
            to: 1
            duration: root.theme.motionRevealMs
            alwaysRunToEnd: true
            easing.type: Easing.OutCubic
        }
        NumberAnimation {
            target: stageContent
            property: "x"
            to: 0
            duration: root.theme.motionRevealMs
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
