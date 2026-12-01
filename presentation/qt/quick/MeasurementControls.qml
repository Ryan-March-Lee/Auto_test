pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量控制：状态行 + 2×2 动作按钮，与 Widgets 的 measurement_controls 同一组动作。
//
// 按钮层级与 QSS 一致：开始用主操作（highlighted），停止/加载/查看连接图用次要；
// 2×2 网格等宽等高，与左栏 288 宽的控制面正好排成两列。
ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property string loadToolTip: ""
    spacing: 8

    Label {
        Layout.fillWidth: true
        objectName: "cableMeasurementStatus"
        text: root.adapter.statusText
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontBody
        wrapMode: Text.Wrap
    }
    GridLayout {
        Layout.fillWidth: true
        columns: 2
        uniformCellWidths: true
        columnSpacing: 8
        rowSpacing: 8

        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "startCableLoss"
            text: root.adapter.startText
            highlighted: true
            square: true
            enabled: root.adapter.canStart
            onClicked: root.adapter.request("start")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "stopCableLoss"
            text: root.adapter.stopText
            square: true
            enabled: root.adapter.canStop
            onClicked: root.adapter.request("stop")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "loadCableLoss"
            text: root.adapter.loadText
            square: true
            readonly property string loadTip: root.loadToolTip
            ToolTip.text: loadTip
            ToolTip.visible: hovered && root.loadToolTip.length > 0
            ToolTip.delay: 500
            enabled: root.adapter.canLoad
            onClicked: root.adapter.request("load")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "viewCableDiagram"
            text: root.adapter.diagramText
            square: true
            onClicked: root.adapter.request("diagram")
        }
    }
}
