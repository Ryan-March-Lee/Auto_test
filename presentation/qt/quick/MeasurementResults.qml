pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var session
    required property var theme
    readonly property var result: session.result
    spacing: 6

    Label {
        text: qsTr("线损总览 · 最大 / 最小 / 平均 (dB)")
        visible: root.result.overview.length > 0
        color: root.theme.text_secondary
    }
    Flow {
        Layout.fillWidth: true
        spacing: 8
        Repeater {
            model: root.result.overview
            delegate: Label {
                required property var modelData
                text: modelData.label + "  " + modelData.value
                color: root.theme.text
                padding: 6
                background: Rectangle { color: root.theme.surface_tint; radius: 6 }
            }
        }
    }
    RowLayout {
        Layout.fillWidth: true
        visible: root.result.frequencies.length > 0
        Flickable {
            Layout.fillWidth: true
            Layout.preferredHeight: frequencyRow.implicitHeight
            contentWidth: frequencyRow.width
            contentHeight: frequencyRow.height
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            Row {
                id: frequencyRow
                spacing: 4
                Repeater {
                    model: root.result.frequencies
                    delegate: MeasurementButton {
                        required property real modelData
                        theme: root.theme
                        text: modelData + " GHz"
                        highlighted: modelData === root.result.current
                        onClicked: root.session.selectFrequency(modelData)
                    }
                }
            }
        }
    }
    Flow {
        Layout.fillWidth: true
        spacing: 12
        Repeater {
            model: root.result.metrics
            delegate: Label {
                required property var modelData
                text: modelData.label + "  " + modelData.value
                color: root.theme.text
            }
        }
    }
    PlotFrame {
        Layout.fillWidth: true
        Layout.fillHeight: true
        plot: root.session.plot
        adapter: root.session.plot.adapter
        theme: root.theme
    }
    Label {
        Layout.fillWidth: true
        text: root.result.summary
        visible: text.length > 0
        elide: Text.ElideRight
        color: root.theme.text_secondary
    }
    Label {
        Layout.fillWidth: true
        text: root.result.source
        textFormat: Text.PlainText
        visible: text.length > 0
        elide: Text.ElideMiddle
        color: root.theme.text_secondary
    }
}
