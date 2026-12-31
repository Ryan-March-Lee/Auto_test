pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量结果：曲线是主角，其余都是它的注脚。
//
// 自上而下：来源与频点信息（回答"这是哪一次测量的哪一段"）→ 曲线面（占满剩余高度）
// → 读数磁贴（当前频点的关键值）→ 可折叠的数据表 → 一行摘要。续测确认不再住在这里：
// 它属于"继续测量"这个动作，住在左栏的续测准备面板里。

ColumnLayout {
    id: root
    required property var session
    required property var theme
    property bool motionEnabled: false

    MeasurementDesign { id: design; theme: root.theme }

    readonly property var result: root.session.result
    readonly property var metrics: root.session.result.metrics ? root.session.result.metrics : []
    readonly property int frequencyCount: root.session.result.frequencies
        ? root.session.result.frequencies.length : 0
    readonly property real currentFrequency: root.session.result.current ? root.session.result.current : 0
    readonly property var columns: root.session.result.columns ? root.session.result.columns : []
    readonly property var rows: root.session.result.rows ? root.session.result.rows : []
    readonly property bool empty: root.frequencyCount === 0 && root.metrics.length === 0
        && String(root.result.source || "").length === 0
    property bool tableExpanded: false

    spacing: design.space3

    // ---- 来源与频点 ---------------------------------------------------------
    RowLayout {
        Layout.fillWidth: true
        Layout.fillHeight: false
        spacing: design.space2

        Label {
            objectName: "measurementResultSource"
            Layout.fillWidth: true
            text: root.result.source
            textFormat: Text.PlainText
            visible: text.length > 0
            elide: Text.ElideMiddle
            color: design.textSecondary
            font.pointSize: design.fontCaption
            Layout.alignment: Qt.AlignVCenter
        }
        Item { Layout.fillWidth: true; visible: !(root.result.source || "").length }
        Label {
            objectName: "measurementFrequencyCount"
            visible: root.frequencyCount > 0
            text: qsTr("%1 频点").arg(root.frequencyCount)
            color: design.accentText
            font.pointSize: design.fontCaption
            font.weight: Font.DemiBold
            Layout.alignment: Qt.AlignVCenter
            padding: 3
            leftPadding: 10
            rightPadding: 10
            background: Rectangle {
                radius: design.radiusChip
                color: design.accentSoft
                border.width: 1
                border.color: design.accentBorder
            }
        }
        Label {
            objectName: "measurementCurrentFrequency"
            visible: root.currentFrequency > 0
            text: qsTr("当前 %1 GHz").arg(root.currentFrequency.toFixed(2))
            color: design.textSecondary
            font.pointSize: design.fontCaption
            Layout.alignment: Qt.AlignVCenter
            padding: 3
            leftPadding: 10
            rightPadding: 10
            background: Rectangle {
                radius: design.radiusChip
                color: design.surfaceSunken
                border.width: 1
                border.color: design.border
            }
        }
    }

    // ---- 曲线面 -------------------------------------------------------------
    PlotFrame {
        objectName: "measurementPlot"
        Layout.fillWidth: true
        Layout.fillHeight: true
        Layout.preferredHeight: 1
        Layout.minimumHeight: 160
        frequencyNavigation: root.session.key !== "cable_loss"
        zoomControls: false
        traceInteraction: root.session.key !== "cable_loss"
        plot: root.session.plot
        adapter: root.session.plot.adapter
        theme: root.theme
    }

    Label {
        Layout.fillWidth: true
        visible: root.empty
        text: qsTr("开始测量后，曲线与读数会显示在这里。")
        color: design.textMuted
        font.pointSize: design.fontCaption
        horizontalAlignment: Text.AlignHCenter
    }

    // ---- 读数磁贴 -----------------------------------------------------------
    Flow {
        objectName: "measurementMetricStrip"
        Layout.fillWidth: true
        Layout.fillHeight: false
        visible: root.metrics.length > 0
        spacing: design.space2

        Repeater {
            model: root.metrics
            delegate: Rectangle {
                id: chip
                required property var modelData
                required property int index
                objectName: "measurementMetric" + index
                implicitWidth: chipColumn.implicitWidth + 2 * design.space3
                implicitHeight: chipColumn.implicitHeight + design.space3
                radius: design.radiusControl
                color: design.surfaceSunken
                border.width: 1
                border.color: design.border

                ColumnLayout {
                    id: chipColumn
                    anchors.centerIn: parent
                    spacing: 2
                    Label {
                        text: chip.modelData.label || ""
                        color: design.textMuted
                        font.pointSize: design.fontCaption
                    }
                    Label {
                        text: (chip.modelData.value || "—")
                            + (chip.modelData.unit ? " " + chip.modelData.unit : "")
                        color: design.text
                        font.pointSize: design.fontBody
                        font.weight: Font.DemiBold
                    }
                }
            }
        }
    }

    // ---- 数据表（默认收起）--------------------------------------------------
    ColumnLayout {
        Layout.fillWidth: true
        Layout.fillHeight: false
        visible: root.columns.length > 0
        spacing: design.space2

        RowLayout {
            Layout.fillWidth: true
            spacing: design.space2

            WorkspaceButton {
                ds: design
                size: "sm"
                variant: "ghost"
                text: root.tableExpanded ? qsTr("收起数据表") : qsTr("展开数据表")
                onClicked: root.tableExpanded = !root.tableExpanded
            }
            Item { Layout.fillWidth: true }
            Label {
                visible: root.rows.length > 0
                text: qsTr("%1 行").arg(root.rows.length)
                color: design.textMuted
                font.pointSize: design.fontCaption
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: tableColumn.implicitHeight
            visible: root.tableExpanded
            radius: design.radiusControl
            color: design.surface
            border.width: 1
            border.color: design.border
            clip: true

            ColumnLayout {
                id: tableColumn
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                spacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 30
                    spacing: 0
                    Repeater {
                        model: root.columns
                        delegate: Label {
                            required property var modelData
                            Layout.fillWidth: true
                            Layout.leftMargin: design.space3
                            text: modelData
                            color: design.textSecondary
                            font.pointSize: design.fontCaption
                            font.weight: Font.DemiBold
                            elide: Text.ElideRight
                        }
                    }
                }
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 1
                    color: design.hairline
                }
                ListView {
                    Layout.fillWidth: true
                    Layout.preferredHeight: Math.min(196, Math.max(0, contentHeight))
                    clip: true
                    model: root.rows
                    ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }
                    delegate: Rectangle {
                        id: rowItem
                        required property var modelData
                        required property int index
                        width: ListView.view ? ListView.view.width : 0
                        height: 28
                        color: index % 2 === 1 ? design.surfaceSubtle : design.surface
                        RowLayout {
                            anchors.fill: parent
                            spacing: 0
                            Repeater {
                                model: rowItem.modelData
                                delegate: Label {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    Layout.leftMargin: design.space3
                                    text: modelData
                                    color: design.text
                                    font.pointSize: design.fontCaption
                                    font.family: root.theme.font_mono
                                    elide: Text.ElideRight
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // ---- 摘要 ---------------------------------------------------------------
    Label {
        objectName: "measurementResultSummary"
        Layout.fillWidth: true
        Layout.fillHeight: false
        text: root.result.summary
        visible: text.length > 0
        wrapMode: Text.Wrap
        color: design.textSecondary
        font.pointSize: design.fontCaption
        leftPadding: design.space3
        rightPadding: design.space3
        topPadding: design.space2
        bottomPadding: design.space2
        background: Rectangle {
            color: design.surfaceSunken
            border.width: 1
            border.color: design.border
            radius: design.radiusControl
        }
    }
}
