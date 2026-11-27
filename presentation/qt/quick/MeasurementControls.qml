pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    spacing: 8

    Label {
        Layout.fillWidth: true
        objectName: "cableMeasurementStatus"
        text: root.adapter.statusText
        color: root.theme.text_secondary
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
            enabled: root.adapter.canStart
            onClicked: root.adapter.request("start")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "stopCableLoss"
            text: root.adapter.stopText
            enabled: root.adapter.canStop
            onClicked: root.adapter.request("stop")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "loadCableLoss"
            text: root.adapter.loadText
            enabled: root.adapter.canLoad
            onClicked: root.adapter.request("load")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "viewCableDiagram"
            text: root.adapter.diagramText
            onClicked: root.adapter.request("diagram")
        }
    }
}
