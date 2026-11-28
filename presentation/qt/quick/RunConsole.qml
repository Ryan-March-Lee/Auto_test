pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var facts
    required property var theme
    objectName: "measurementRunConsole"
    implicitWidth: content.implicitWidth + 24
    implicitHeight: content.implicitHeight + 24
    color: theme.surface
    border.color: theme.border
    radius: parseFloat(theme.radius_soft)

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 12
        Label {
            text: qsTr("运行控制台")
            color: root.theme.text
            font.bold: true
        }
        Label {
            objectName: "measurementRunId"
            Layout.fillWidth: true
            text: root.facts.runId || qsTr("未连接运行")
            textFormat: Text.PlainText
            elide: Text.ElideMiddle
            color: root.theme.text
            ToolTip.text: [root.facts.runId, root.facts.started, root.facts.directory].filter(Boolean).join("\n")
            ToolTip.visible: hovered.hovered && root.facts.runId !== ""
            HoverHandler { id: hovered }
        }
        Repeater {
            model: root.facts.checks
            delegate: RowLayout {
                id: check
                required property var modelData
                Layout.fillWidth: true
                Label {
                    text: check.modelData.label
                    color: root.theme.text
                }
                Label {
                    Layout.fillWidth: true
                    text: check.modelData.detail
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    horizontalAlignment: Text.AlignRight
                    color: check.modelData.state === "ready" ? root.theme.success_pressed
                        : check.modelData.state === "waiting" ? root.theme.warning : root.theme.text_secondary
                }
            }
        }
    }
}
