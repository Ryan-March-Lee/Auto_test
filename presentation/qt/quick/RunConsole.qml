pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

MeasurementSurface {
    id: root
    required property var facts
    objectName: "measurementRunConsole"
    title: qsTr("运行控制台")

    ColumnLayout {
        Layout.fillWidth: true
        spacing: 2
        RowLayout {
            Layout.fillWidth: true
            Label {
                text: qsTr("运行时间")
                color: root.theme.text_muted
                font.pointSize: parseFloat(root.theme.font_small)
            }
            Label {
                objectName: "measurementRunId"
                Layout.fillWidth: true
                text: root.facts.started || (root.facts.runId ? qsTr("已连接运行") : qsTr("未连接"))
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                horizontalAlignment: Text.AlignRight
                color: root.theme.text
                font.pointSize: parseFloat(root.theme.font_small)
                ToolTip.text: [root.facts.runId, root.facts.started].filter(Boolean).join("\n")
                ToolTip.visible: hovered.hovered && root.facts.runId !== ""
                HoverHandler { id: hovered }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Label {
                text: qsTr("运行目录")
                color: root.theme.text_muted
                font.pointSize: parseFloat(root.theme.font_small)
            }
            Label {
                Layout.fillWidth: true
                text: root.facts.directory ? qsTr("已创建")
                    : root.facts.archiveConfigured ? qsTr("等待运行") : qsTr("未配置")
                horizontalAlignment: Text.AlignRight
                color: root.theme.text_secondary
                font.pointSize: parseFloat(root.theme.font_small)
                elide: Text.ElideMiddle
                ToolTip.text: root.facts.directory
                ToolTip.visible: directoryHover.hovered && root.facts.directory !== ""
                HoverHandler { id: directoryHover }
            }
        }
        Rectangle {
            Layout.fillWidth: true
            Layout.topMargin: 4
            Layout.bottomMargin: 2
            Layout.preferredHeight: 1
            color: root.theme.border
        }
        Label {
            text: qsTr("前置检查")
            color: root.theme.text_secondary
            font.bold: true
            font.pointSize: parseFloat(root.theme.font_small)
        }
        Repeater {
            model: root.facts.checks
            delegate: RowLayout {
                id: check
                required property var modelData
                Layout.fillWidth: true
                spacing: 8
                Rectangle {
                    Layout.alignment: Qt.AlignVCenter
                    Layout.preferredWidth: 8
                    Layout.preferredHeight: 8
                    radius: 4
                    color: check.modelData.state === "ready" ? root.theme.success
                         : check.modelData.state === "waiting" ? root.theme.warning : root.theme.disabled_text
                }
                Label {
                    text: check.modelData.label
                    color: root.theme.text
                    font.pointSize: parseFloat(root.theme.font_small)
                }
                Label {
                    Layout.fillWidth: true
                    text: check.modelData.detail
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    horizontalAlignment: Text.AlignRight
                    font.pointSize: parseFloat(root.theme.font_small)
                    color: check.modelData.state === "ready" ? root.theme.success_pressed
                        : check.modelData.state === "waiting" ? root.theme.warning : root.theme.text_secondary
                }
            }
        }
    }
}
