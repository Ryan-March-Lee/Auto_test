pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量工作台外壳：与 Widgets 的 MeasurementWorkspace 同一条结构。
//
// 顶栏 52px（白到极浅蓝的竖向渐变 + 底部 1px 冷蓝分隔线）：左侧阶段条，右侧 1px 分隔线、
// 模式徽标、动效开关与“配置”。其下是 2px 进度发丝线，再下面是内容槽：
// 左栏固定 288（MEASUREMENT_LEFT_PANEL_WIDTH）放运行控制台、测量控制、归档提示与最近
// 状态；右侧是结果面。阶段切换沿用 Widgets 的 220ms 淡入 + 10px 轻移。
ColumnLayout {
    id: root
    required property var workspace
    required property var theme
    required property var wizard
    objectName: "measurementWorkspace"
    spacing: 0

    //: 与 theme.MEASUREMENT_LEFT_PANEL_WIDTH / measurement_workspace._CONTENT_MARGINS 一致。
    readonly property int leftPanelWidth: 288
    readonly property int topBarHeight: 52

    // ---- 顶栏 ---------------------------------------------------------------
    Item {
        Layout.fillWidth: true
        Layout.preferredHeight: root.topBarHeight
        Rectangle {
            anchors.fill: parent
            gradient: Gradient {
                GradientStop { position: 0; color: root.theme.surface }
                GradientStop { position: 1; color: root.theme.surface_tint }
            }
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: 1
                color: root.theme.border
            }
        }
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 16
            anchors.rightMargin: 16
            spacing: 12
            StageRail {
                Layout.fillWidth: true
                Layout.preferredHeight: implicitHeight
                adapter: root.workspace.rail
                theme: root.workspace.railTheme
            }
            Rectangle {
                Layout.preferredWidth: 1
                Layout.preferredHeight: 22
                color: root.theme.border
            }
            WorkspaceStatus { adapter: root.workspace.badge }
            MeasurementButton {
                objectName: "workspaceMotion"
                theme: root.theme
                text: root.wizard.motionEnabled ? qsTr("关闭动效") : qsTr("开启动效")
                onClicked: root.wizard.motionEnabled = !root.wizard.motionEnabled
            }
            // “配置”是工具动作，不是第五个阶段：与 measure_workspace 的 ghost 入口一致。
            MeasurementButton {
                objectName: "cableLossReturn"
                theme: root.theme
                text: qsTr("配置")
                onClicked: root.workspace.returnToConfiguration()
            }
        }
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
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "visualization"
                sourceComponent: HistoryWorkspace { history: root.workspace.history; theme: root.theme }
            }
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "cable_loss"
                sourceComponent: MeasurementStagePage { session: root.workspace.cableLossSession }
            }
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "driver_mapping"
                sourceComponent: MeasurementStagePage { session: root.workspace.driverMappingSession }
            }
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "amplifier"
                sourceComponent: MeasurementStagePage { session: root.workspace.amplifierSession }
            }
        }
    }

    component MeasurementStagePage: RowLayout {
        id: measurementStage
        required property var session
        spacing: 12
        ColumnLayout {
            Layout.preferredWidth: root.leftPanelWidth
            Layout.maximumWidth: root.leftPanelWidth
            Layout.fillHeight: true
            Layout.alignment: Qt.AlignTop
            spacing: 12
            RunConsole {
                Layout.fillWidth: true
                facts: measurementStage.session.console
                theme: root.theme
            }
            MeasurementSurface {
                Layout.fillWidth: true
                theme: root.theme
                title: qsTr("测量控制")
                MeasurementControls {
                    Layout.fillWidth: true
                    adapter: measurementStage.session.controls
                    theme: root.theme
                }
            }
            // 归档提示：浅暖底 + 警示边（archivalBanner），只在有归档结果时出现。
            Label {
                objectName: "measurementArchival"
                Layout.fillWidth: true
                text: measurementStage.session.archivalText
                textFormat: Text.PlainText
                visible: text.length > 0
                wrapMode: Text.Wrap
                color: root.theme.text
                font.pointSize: root.theme.fontSmall
                padding: 8
                background: Rectangle {
                    color: root.theme.warning_soft
                    border.width: 1
                    border.color: root.theme.warning
                    radius: 10
                }
            }
            // 校准来源：一行一条，等宽省略（与测量页的“数据来源”同样式）。
            Repeater {
                model: measurementStage.session.calibrationSources ?? []
                delegate: Label {
                    required property string modelData
                    required property int index
                    objectName: "measurementCalibrationSource" + index
                    Layout.fillWidth: true
                    text: modelData
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    color: root.theme.text_secondary
                    font.pointSize: root.theme.fontSmall
                }
            }
            StatusLine {
                Layout.fillWidth: true
                adapter: root.workspace.status
                theme: root.theme
            }
            Item { Layout.fillHeight: true }
        }
        MeasurementSurface {
            Layout.fillWidth: true
            Layout.fillHeight: true
            title: qsTr("测量结果")
            theme: root.theme
            MeasurementResults {
                Layout.fillWidth: true
                Layout.fillHeight: true
                session: measurementStage.session
                theme: root.theme
            }
        }
    }

    //: 阶段切换过渡：只动画进入的页（旧页立即隐藏），220ms 淡入 + 10px 轻移。
    ParallelAnimation {
        id: reveal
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
                stageContent.x = -root.theme.motionSlidePx * direction;
                stageContent.opacity = 0;
                reveal.start();
            }
        }
    }
}
