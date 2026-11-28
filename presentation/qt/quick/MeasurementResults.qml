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
            objectName: "measurementFrequencies"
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
                        objectName: "measurementFrequency" + modelData
                        theme: root.theme
                        text: modelData + " GHz"
                        highlighted: modelData === root.result.current
                        onClicked: root.session.selectFrequency(modelData)
                    }
                }
            }
        }
        MeasurementButton {
            objectName: "measurementFollowLatest"
            theme: root.theme
            visible: root.result.browsing
            text: qsTr("跟随最新")
            onClicked: root.session.followLatest()
        }
    }
    Flow {
        Layout.fillWidth: true
        spacing: 12
        Repeater {
            model: root.result.metrics
            delegate: Label {
                required property var modelData
                objectName: "measurementMetric" + modelData.label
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
    RowLayout {
        Layout.fillWidth: true
        visible: root.result.rows.length > 0
        Repeater {
            model: root.result.columns
            delegate: Label {
                required property string modelData
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                text: modelData
                font.bold: true
                color: root.theme.text_secondary
                horizontalAlignment: Text.AlignRight
            }
        }
    }
    ListView {
        id: resultTable
        objectName: "measurementResultTable"
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(contentHeight, 100)
        visible: count > 0
        clip: true
        model: root.result.rows
        ScrollBar.vertical: ScrollBar {}
        delegate: RowLayout {
            id: resultRow
            required property var modelData
            width: resultTable.width - 12
            Repeater {
                model: resultRow.modelData
                delegate: Label {
                    required property string modelData
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1
                    text: modelData
                    color: root.theme.text
                    font.family: root.theme.font_mono
                    horizontalAlignment: Text.AlignRight
                }
            }
        }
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
