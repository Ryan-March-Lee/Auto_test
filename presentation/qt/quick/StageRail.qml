pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 阶段导航：一条横向的步骤带（也支持纵向列表）。
//
// 每个阶段是一枚真实按钮：左侧编号圆点按状态着色（待测灰、进行中主色、已完成绿、
// 已停止橙、失败红、未启用浅灰），中间是阶段名与一行说明，右侧是一枚状态字形。
// 当前阶段底下是一块随选择滑动的主色浅底（180ms），键盘可达，悬停给出完整说明。
//
// 与旧版相比只改了两件事：编号圆点承担状态色（一眼看出走到哪一步），说明行降为
// 次级文字（不再与标题争权重）。状态字形与文字保持原语义，测试与无障碍描述不变。

Item {
    id: rail
    objectName: "measurementStageRailRoot"
    required property var adapter
    required property var theme
    enabled: adapter.hostEnabled

    property int stageGap: 8
    property int stageMinimumWidth: 128
    property int stageMinimumHeight: 66
    property int badgeDiameter: 26
    property int orientation: Qt.Horizontal
    property bool showFrame: false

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
    readonly property var stateColors: ({
        pending: theme.border_strong, active: theme.primary, completed: theme.success,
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

    Rectangle {
        anchors.fill: parent
        color: rail.theme.surface
        visible: rail.showFrame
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

    //: 呼吸点：1600ms 一轮（MOTION_BREATH_MS），没有进行中的阶段时停下。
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

    //: 当前阶段指示块：浅主色底 + 主色浅边，随选择滑动。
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
                readonly property bool filled: stage.enabled && stage.displayState !== "pending"
                property string previousState: "pending"
                property real completionTint: 0

                objectName: "stage_" + modelData.key
                Layout.fillWidth: false
                Layout.fillHeight: true
                Layout.preferredWidth: rail.vertical ? -1 : rail.cellWidth
                Layout.preferredHeight: rail.vertical ? rail.cellHeight : -1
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
                //: 满 delay 后再点阶段，第一次点击只会关掉提示、不会激活阶段。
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
                    spacing: 10

                    Item { Layout.preferredWidth: rail.vertical ? 10 : 8 }
                    Rectangle {
                        Layout.preferredWidth: rail.badgeDiameter
                        Layout.preferredHeight: rail.badgeDiameter
                        Layout.alignment: Qt.AlignVCenter
                        radius: width / 2
                        color: !stage.enabled ? rail.theme.disabled_bg
                            : stage.filled ? stage.stateColor : rail.theme.surface_sunken
                        border.width: 1
                        border.color: !stage.enabled ? rail.theme.border
                            : stage.filled ? stage.stateColor : rail.theme.border_strong

                        Text {
                            anchors.centerIn: parent
                            text: stage.modelData.number
                            font: rail.theme.badgeFont
                            color: !stage.enabled ? rail.theme.disabled_text
                                : stage.filled ? rail.theme.surface : rail.theme.text_secondary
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
                                : stage.selected ? rail.theme.primary_pressed
                                : rail.hasSelection ? rail.theme.text : rail.theme.text_secondary
                        }
                        Text {
                            objectName: "stageDetail"
                            Layout.fillWidth: true
                            visible: !rail.vertical || rail.cellHeight >= 52
                            text: !stage.enabled && stage.modelData.measurable ? stage.statusText
                                : stage.showSummary ? stage.modelData.summary : stage.modelData.subtitle
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            font: rail.theme.smallFont
                            color: stage.enabled ? rail.theme.text_muted : rail.theme.disabled_text
                        }
                    }

                    Text {
                        objectName: "stageStatus"
                        Layout.preferredWidth: 14
                        Layout.rightMargin: rail.vertical ? 12 : 8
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
