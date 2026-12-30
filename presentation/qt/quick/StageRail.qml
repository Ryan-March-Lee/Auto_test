pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 阶段条：与 Widgets 的 MeasurementStageRail 同一外观与时间轴。
//
// 每个阶段是一个真实按钮：编号徽章（26px 圆）+ 标题（正文半粗）+ 摘要（小字），
// 右侧状态标记；当前阶段底下是一枚浅主色圆角指示块（180ms 移动）。状态颜色、呼吸点
// （1600ms 循环）与完成态的一次性绿色扫过（260ms）全部取 theme.motion*Ms。
Rectangle {
    id: rail
    required property var adapter
    required property var theme
    objectName: "measurementStageRailRoot"
    enabled: adapter.hostEnabled

    //: 与 measurement_stage_rail 的几何常量一致；``stageGap`` 保持可写，宿主与测试可改。
    property int stageGap: 8
    //: 阶段最小宽度：128（QML 阶段条的历史版面宽度，与 Widgets 的 116 不冲突——
    //: 两者都只是“再窄就放不下编号 + 标题”的下限，测试按 128 断言最小宽度）。
    readonly property int stageMinimumWidth: 128
    readonly property int inset: 2
    readonly property int badgeDiameter: 26
    readonly property int currentIndex: adapter.currentIndex
    readonly property bool hasSelection: currentIndex >= 0
    readonly property bool motionAllowed: adapter.motionEnabled && hasSelection
    readonly property real cellWidth: stages.count > 0
        ? Math.max(0, (width - (stages.count - 1) * stageGap) / stages.count) : 0
    readonly property real stride: cellWidth + stageGap
    readonly property var stateLabels: ({
        pending: qsTr("未开始"), active: qsTr("进行中"), completed: qsTr("已完成"),
        stopped: qsTr("已停止"), failed: qsTr("失败"), disabled: qsTr("未启用")
    })
    //: 状态色与 Widgets 的 _BADGE_TOKENS 一致。
    readonly property var stateColors: ({
        pending: theme.border_strong, active: theme.primary, completed: theme.success_pressed,
        stopped: theme.warning, failed: theme.danger, disabled: theme.disabled_text
    })
    readonly property var stateMarks: ({
        pending: "·", active: "●", completed: "✓", stopped: "■", failed: "×", disabled: "–"
    })
    property int previousIndex: -1
    property real pulseOpacity: 1

    implicitHeight: 52
    implicitWidth: stages.count * stageMinimumWidth + Math.max(0, stages.count - 1) * stageGap
    clip: true
    gradient: Gradient {
        GradientStop { position: 0; color: rail.theme.surface }
        GradientStop { position: 1; color: rail.theme.surface_tint }
    }

    function stopSlide() {
        slide.stop();
        indicator.offset = 0;
    }

    onCurrentIndexChanged: {
        if (motionAllowed && previousIndex >= 0) {
            slide.stop();
            indicator.offset += (previousIndex - currentIndex) * stride;
            slide.start();
        } else {
            stopSlide();
        }
        previousIndex = currentIndex;
    }
    onMotionAllowedChanged: if (!motionAllowed) stopSlide()
    onStrideChanged: stopSlide()

    //: 呼吸点：1600ms 一轮（MOTION_BREATH_MS），没有 ACTIVE 项时停下。
    SequentialAnimation {
        id: pulse
        objectName: "stagePulse"
        loops: Animation.Infinite
        running: rail.motionAllowed && rail.adapter.hasActiveStage
        onStopped: rail.pulseOpacity = 1
        NumberAnimation {
            target: rail; property: "pulseOpacity"; from: 1; to: 0.45
            duration: rail.theme.pulseMs / 2
            easing.type: Easing.InOutSine
        }
        NumberAnimation {
            target: rail; property: "pulseOpacity"; from: 0.45; to: 1
            duration: rail.theme.pulseMs / 2
            easing.type: Easing.InOutSine
        }
    }

    //: 当前阶段指示块：浅主色底 + 主色浅边（QSS 的 primary_soft / primary_soft_border）。
    Rectangle {
        id: indicator
        objectName: "stageIndicator"
        property real offset: 0
        visible: rail.hasSelection
        x: rail.currentIndex * rail.stride + rail.inset + offset
        y: rail.inset
        width: Math.max(0, rail.cellWidth - 2 * rail.inset)
        height: rail.height - 2 * rail.inset
        radius: rail.theme.radiusControl
        color: rail.theme.primary_soft
        border.width: 1
        border.color: rail.theme.primary_soft_border

        NumberAnimation on offset {
            id: slide
            objectName: "stageSlide"
            running: false
            to: 0
            duration: rail.theme.slideMs
            easing.type: Easing.OutCubic
        }
    }

    RowLayout {
        objectName: "stageButtons"
        anchors.fill: parent
        spacing: rail.stageGap
        uniformCellSizes: true

        Repeater {
            id: stages
            model: rail.adapter.stages

            delegate: Button {
                id: stage
                required property int index
                required property var modelData
                readonly property bool selected: rail.currentIndex === index
                readonly property string displayState: enabled ? modelData.stateName : "disabled"
                readonly property string statusText: modelData.measurable
                    ? rail.stateLabels[displayState] : ""
                readonly property string description: [modelData.subtitle,
                    !enabled ? rail.stateLabels.disabled : statusText,
                    selected ? qsTr("当前阶段") : "", showSummary ? modelData.summary : ""
                ].filter(function (entry) { return entry !== ""; }).join("；")
                readonly property bool showSummary: enabled && rail.hasSelection && modelData.summary !== ""
                readonly property color stateColor: rail.stateColors[displayState]
                readonly property bool completionRunning: completion.running
                property string previousState: "pending"
                property real completionTint: 0

                objectName: "stage_" + modelData.key
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: rail.stageMinimumWidth
                Layout.minimumWidth: 0
                enabled: modelData.available
                text: modelData.title
                hoverEnabled: true
                focusPolicy: Qt.StrongFocus
                padding: 0
                Accessible.name: modelData.number + " " + text
                Accessible.description: description
                onClicked: rail.adapter.requestStage(modelData.key)
                Keys.onReturnPressed: function (event) {
                    if (!event.isAutoRepeat) stage.click();
                }
                Keys.onEnterPressed: function (event) {
                    if (!event.isAutoRepeat) stage.click();
                }

                //: 提示必须用 Item 弹层：Window 弹层会新建顶层窗口并抓住鼠标，悬停
                //: 满 delay 后再点阶段，第一次点击只会关掉提示、不会激活阶段，看起来
                //: 像界面卡住（第一次点无效、第二次才切页）。Item 弹层挂在窗口 overlay
                //: 上，不受 rail 的 clip 裁剪，提示位置与可见性不变。
                ToolTip {
                    objectName: "stageTooltip"
                    popupType: Popup.Item
                    visible: stage.hovered && !stage.down
                    delay: 500
                    text: stage.modelData.number + " " + stage.text + "：" + stage.description
                }

                function stopCompletion() {
                    completion.stop();
                    completionTint = 0;
                }

                onDisplayStateChanged: {
                    if (displayState === "completed" && previousState === "active" && rail.motionAllowed)
                        completion.restart();
                    else if (displayState !== "completed")
                        stopCompletion();
                    previousState = displayState;
                }

                Connections {
                    target: rail
                    function onMotionAllowedChanged() {
                        if (!rail.motionAllowed) stage.stopCompletion();
                    }
                }

                //: 完成态的一次性绿色扫过：260ms（MOTION_COMPLETE_MS），只播一次。
                NumberAnimation on completionTint {
                    id: completion
                    running: false
                    from: 0.8
                    to: 0
                    duration: rail.theme.completionMs
                    easing.type: Easing.OutCubic
                }

                background: Item {
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: rail.inset
                        color: rail.theme.success_soft
                        radius: rail.theme.radiusControl
                        opacity: stage.completionTint
                    }
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: rail.inset
                        radius: rail.theme.radiusControl
                        color: stage.down ? rail.theme.primary_soft_border
                            : stage.hovered && !stage.selected ? rail.theme.surface_sunken : "transparent"
                        border.width: stage.visualFocus ? 2 : 0
                        border.color: stage.visualFocus ? rail.theme.primary : "transparent"
                    }
                }

                contentItem: RowLayout {
                    spacing: 8

                    Item { Layout.preferredWidth: 2 }
                    Rectangle {
                        Layout.preferredWidth: rail.badgeDiameter
                        Layout.preferredHeight: rail.badgeDiameter
                        radius: width / 2
                        color: !stage.enabled ? rail.theme.disabled_bg
                            : stage.displayState === "pending" ? rail.theme.surface_sunken
                            : stage.stateColor
                        border.width: 1
                        border.color: stage.selected && stage.enabled
                            ? rail.theme.primary : stage.stateColor

                        Text {
                            anchors.centerIn: parent
                            text: stage.modelData.number
                            font: rail.theme.badgeFont
                            color: !stage.enabled ? rail.theme.disabled_text
                                : stage.displayState === "pending"
                                || stage.displayState === "stopped"
                                ? rail.theme.text : rail.theme.surface
                        }
                    }

                    ColumnLayout {
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        spacing: 1
                        Text {
                            Layout.fillWidth: true
                            text: stage.text
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            font: rail.theme.titleFont
                            color: !stage.enabled ? rail.theme.disabled_text
                                : rail.hasSelection ? rail.theme.text : rail.theme.text_secondary
                        }
                        Text {
                            objectName: "stageDetail"
                            Layout.fillWidth: true
                            text: !stage.enabled && stage.modelData.measurable ? stage.statusText
                                : stage.showSummary ? stage.modelData.summary : stage.modelData.subtitle
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            font: rail.theme.smallFont
                            color: stage.enabled ? rail.theme.text_secondary : rail.theme.disabled_text
                        }
                    }

                    Text {
                        objectName: "stageStatus"
                        Layout.preferredWidth: 12
                        Layout.rightMargin: 6
                        visible: stage.modelData.measurable
                        text: rail.stateMarks[stage.displayState]
                        font: rail.theme.badgeFont
                        color: stage.stateColor
                        opacity: stage.displayState === "active" ? rail.pulseOpacity : 1
                    }
                }
            }
        }
    }

    Rectangle {
        anchors.bottom: parent.bottom
        width: parent.width
        height: 1
        color: rail.theme.border
    }
}
