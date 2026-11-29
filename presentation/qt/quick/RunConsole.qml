pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 运行控制台：左栏的“运行时间 / 运行目录 + 前置检查”小面。
//
// 与 Widgets 的 measurement_console 同一组事实：
// - 运行时间：标签用 text_muted 小字，值用正文色小字、右侧省略，tooltip 里留完整
//   run id 与开始时间；
// - 运行目录：已创建 / 等待运行 / 未配置三种文本，tooltip 里留路径；
// - 一条 1px 发丝线之后是“前置检查”列表：8px LED（ivory ready / warning waiting /
//   灰 optional）+ 标签 + 右对齐的说明。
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
                font.pointSize: root.theme.fontSmall
            }
            Label {
                objectName: "measurementRunId"
                Layout.fillWidth: true
                text: root.facts.started || (root.facts.runId ? qsTr("已连接运行") : qsTr("未连接"))
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                horizontalAlignment: Text.AlignRight
                color: root.theme.text
                font.pointSize: root.theme.fontSmall
                font.weight: Font.DemiBold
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
                font.pointSize: root.theme.fontSmall
            }
            Label {
                Layout.fillWidth: true
                text: root.facts.directory ? qsTr("已创建")
                    : root.facts.archiveConfigured ? qsTr("等待运行") : qsTr("未配置")
                horizontalAlignment: Text.AlignRight
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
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
            font.pointSize: root.theme.fontSmall
            font.weight: Font.DemiBold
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
                         : check.modelData.state === "waiting" ? root.theme.warning
                         : root.theme.disabled_text
                }
                Label {
                    text: check.modelData.label
                    color: root.theme.text
                    font.pointSize: root.theme.fontSmall
                }
                Label {
                    Layout.fillWidth: true
                    text: check.modelData.detail
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    horizontalAlignment: Text.AlignRight
                    font.pointSize: root.theme.fontSmall
                    color: check.modelData.state === "ready" ? root.theme.success_pressed
                        : check.modelData.state === "waiting" ? root.theme.warning
                        : root.theme.text_secondary
                }
            }
        }
    }
}
