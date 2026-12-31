pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 阶段导航：同一个组件既支持顶栏的横向条（默认），也支持侧栏的纵向列表。
//
// 每个阶段是一个真实按钮：编号徽章（圆）+ 标题（界面小标题半粗）+ 摘要（小字），
// 右侧状态标记；当前阶段底下是一枚浅主色圆角指示块（180ms 移动）。状态颜色、呼吸点
// （1600ms 循环）与完成态的一次性绿色扫过（260ms）全部取 theme.motion*Ms。
//
// 方向只改版面：``orientation`` 为 ``Qt.Horizontal`` 时是历史版顶栏阶段条（单元格
// 等宽、指示块左右滑动），为 ``Qt.Vertical`` 时单元格等高、指示块上下滑动。
// 两种方向共用同一个适配器、同一份配色与同一套时间轴。
Rectangle {
    id: rail
    required property var adapter
    required property var theme
    objectName: "measurementStageRailRoot"
    enabled: adapter.hostEnabled

    //: 与共享几何常量一致；``stageGap`` 保持可写，宿主与测试可改。
    property int stageGap: 8
    //: 单元格的最小尺寸：横向是宽度下限（测试按 128 断言），纵向是高度下限。
    property int stageMinimumWidth: 128
    property int stageMinimumHeight: 66
    property int badgeDiameter: 26
    property int orientation: Qt.Horizontal
    //: 是否画自己的白底与底部分隔线：顶栏版本需要，卡内版本由卡片提供背景。
    property bool showFrame: true
    readonly property int inset: 2
    readonly property bool vertical: orientation === Qt.Vertical
    readonly property int currentIndex: adapter.currentIndex
    readonly property bool hasSelection: currentIndex >= 0
    readonly property bool motionAllowed: adapter.motionEnabled && hasSelection
    readonly property real cellWidth: !vertical && stages.count > 0
        ? Math.max(0, (width - (stages.count - 1) * stageGap) / stages.count) : width
    readonly property real cellHeight: vertical && stages.count > 0
        ? Math.max(0, (height - (stages.count - 1) * stageGap) / stages.count) : height
    readonly property real stride: vertical ? cellHeight + stageGap : cellWidth + stageGap
    readonly property var stateLabels: ({
        pending: qsTr("未开始"), active: qsTr("进行中"), completed: qsTr("已完成"),
        stopped: qsTr("已停止"), failed: qsTr("失败"), disabled: qsTr("未启用")
    })
    //: 状态色与共享语义色一致。
    readonly property var stateColors: ({
        pending: theme.border_strong, active: theme.primary, completed: theme.success_pressed,
        stopped: theme.warning, failed: theme.danger, disabled: theme.disabled_text
    })
    readonly property var stateMarks: ({
        pending: "·", active: "●", completed: "✓", stopped: "■", failed: "×", disabled: "–"
    })
    property int previousIndex: -1
    property real pulseOpacity: 1

    implicitHeight: vertical
        ? stages.count * stageMinimumHeight + Math.max(0, stages.count - 1) * stageGap : 52
    implicitWidth: vertical
        ? stageMinimumWidth
        : stages.count * stageMinimumWidth + Math.max(0, stages.count - 1) * stageGap
    clip: true
    gradient: showFrame ? frameGradient : null

    Gradient {
        id: frameGradient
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

    //: 当前阶段指示块：浅主色底 + 主色浅边（primary_soft / primary_soft_border）。
    Rectangle {
        id: indicator
        objectName: "stageIndicator"
        property real offset: 0
        visible: rail.hasSelection
        x: rail.vertical ? rail.inset : rail.currentIndex * rail.stride + rail.inset + offset
        y: rail.vertical ? rail.currentIndex * rail.stride + rail.inset + offset : rail.inset
        width: rail.vertical ? Math.max(0, rail.width - 2 * rail.inset)
            : Math.max(0, rail.cellWidth - 2 * rail.inset)
        height: rail.vertical ? Math.max(0, rail.cellHeight - 2 * rail.inset)
            : rail.height - 2 * rail.inset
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

    GridLayout {
        id: stageRow
        objectName: "stageButtons"
        anchors.fill: parent
        columns: rail.vertical ? 1 : Math.max(1, stages.count)
        columnSpacing: rail.vertical ? 0 : rail.stageGap
        rowSpacing: rail.vertical ? rail.stageGap : 0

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
                Layout.preferredWidth: rail.vertical ? -1 : rail.stageMinimumWidth
                Layout.preferredHeight: rail.vertical ? rail.stageMinimumHeight : -1
                Layout.minimumWidth: 0
                Layout.minimumHeight: 0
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
                        //: 纵向列表用一条极细的分隔线把每一行分开，行距较大时不散。
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: parent.bottom
                        anchors.leftMargin: rail.inset + 4
                        anchors.rightMargin: rail.inset + 4
                        height: 1
                        color: rail.theme.border
                        visible: rail.vertical
                    }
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
                    spacing: 10

                    Item { Layout.preferredWidth: rail.vertical ? 10 : 2 }
                    Rectangle {
                        Layout.preferredWidth: rail.badgeDiameter
                        Layout.preferredHeight: rail.badgeDiameter
                        Layout.alignment: Qt.AlignVCenter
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
                        Layout.alignment: Qt.AlignVCenter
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
                            //: 纵向列表被压得很矮时只留标题：副标题会先被裁掉，不如先隐藏。
                            visible: !rail.vertical || rail.cellHeight >= 52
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
                        Layout.preferredWidth: 14
                        Layout.rightMargin: rail.vertical ? 12 : 6
                        Layout.alignment: Qt.AlignVCenter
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
        visible: rail.showFrame && !rail.vertical
    }
}
