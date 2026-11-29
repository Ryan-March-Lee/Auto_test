pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var session
    required property var theme
    readonly property var result: session.result
    readonly property bool cableLoss: session.key === "cable_loss"
    spacing: 10

    RowLayout {
        Layout.fillWidth: true
        Layout.preferredHeight: 108
        visible: root.cableLoss
        spacing: 8

        Repeater {
            model: root.result.overview
            delegate: Rectangle {
                id: overviewCard
                required property var modelData
                Layout.fillWidth: true
                Layout.fillHeight: true
                radius: 8
                color: root.theme.readout_chip_bg
                border.color: root.theme.readout_chip_border

                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 12
                    spacing: 2
                    RowLayout {
                        Layout.fillWidth: true
                        Label {
                            text: overviewCard.modelData.label
                            color: root.theme.readout_text
                            font.bold: true
                            font.pointSize: parseFloat(root.theme.font_body)
                        }
                        Item { Layout.fillWidth: true }
                        Label {
                            text: "dB"
                            color: root.theme.readout_text_muted
                            font.pointSize: parseFloat(root.theme.font_small)
                        }
                    }
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.topMargin: 3
                        Layout.bottomMargin: 3
                        Layout.preferredHeight: 1
                        color: root.theme.readout_chip_border
                    }
                    Repeater {
                        model: [
                            {label: "Max", value: overviewCard.modelData.maximum},
                            {label: "Min", value: overviewCard.modelData.minimum},
                            {label: "Avg", value: overviewCard.modelData.average}
                        ]
                        delegate: RowLayout {
                            required property var modelData
                            id: overviewMetric
                            Layout.fillWidth: true
                            Label {
                                text: overviewMetric.modelData.label
                                color: root.theme.readout_text_muted
                                font.pointSize: parseFloat(root.theme.font_small)
                            }
                            Item { Layout.fillWidth: true }
                            Label {
                                text: overviewMetric.modelData.value
                                color: root.theme.readout_text
                                font.family: root.theme.font_mono
                                font.pointSize: parseFloat(root.theme.font_small)
                            }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }
            }
        }
    }

    Flow {
        Layout.fillWidth: true
        visible: root.cableLoss && root.result.frequencies.length > 0
        spacing: 8
        Repeater {
            model: root.result.metrics
            delegate: Label {
                required property var modelData
                objectName: "measurementMetric" + modelData.label
                text: modelData.label + "  " + modelData.value
                color: root.theme.text_secondary
                padding: 6
                background: Rectangle {
                    color: root.theme.surface_tint
                    border.color: root.theme.border
                    radius: parseFloat(root.theme.radius_control)
                }
            }
        }
    }

    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 96
        visible: !root.cableLoss
        radius: 12
        border.color: root.theme.readout_border
        gradient: Gradient {
            GradientStop { position: 0; color: root.theme.readout_body }
            GradientStop { position: 1; color: root.theme.readout_body_bottom }
        }

        RowLayout {
            anchors.fill: parent
            anchors.margins: 14
            spacing: 14
            ColumnLayout {
                Layout.preferredWidth: 190
                Layout.fillHeight: true
                spacing: 0
                Label {
                    text: qsTr("当前频点")
                    color: root.theme.readout_text_muted
                    font.bold: true
                    font.pointSize: parseFloat(root.theme.font_small)
                }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 4
                    Label {
                        objectName: "measurementCurrentFrequency"
                        text: root.result.frequencies.length > 0
                            ? Number(root.result.current).toFixed(3) : "—"
                        color: root.theme.readout_text
                        font.family: root.theme.font_mono
                        font.pointSize: parseFloat(root.theme.font_readout)
                        font.bold: true
                    }
                    Label {
                        text: root.result.frequencies.length > 0 ? "GHz" : ""
                        color: root.theme.readout_text_muted
                    }
                }
                Rectangle {
                    visible: root.result.active
                    Layout.alignment: Qt.AlignLeft
                    Layout.preferredWidth: 72
                    Layout.preferredHeight: 20
                    radius: 10
                    color: root.theme.readout_chip_bg
                    border.color: root.theme.readout_accent
                    Label {
                        anchors.centerIn: parent
                        text: qsTr("测量中")
                        color: root.theme.readout_accent
                        font.bold: true
                        font.pointSize: parseFloat(root.theme.font_small)
                    }
                }
                Item { Layout.fillHeight: true }
            }
            Rectangle {
                Layout.preferredWidth: 1
                Layout.fillHeight: true
                color: root.theme.readout_border
            }
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: 4
                Label {
                    text: qsTr("最新测量值")
                    color: root.theme.readout_text_muted
                    font.bold: true
                    font.pointSize: parseFloat(root.theme.font_small)
                }
                Flow {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    spacing: 5
                    Repeater {
                        model: root.result.metrics
                        delegate: Rectangle {
                            id: metricCard
                            required property var modelData
                            objectName: "measurementMetric" + modelData.label
                            property string text: modelData.label + "  " + modelData.value
                            width: Math.max(96, (parent.width - 15) / Math.min(4, root.result.metrics.length))
                            height: 54
                            radius: 8
                            color: root.theme.readout_chip_bg
                            border.color: root.theme.readout_chip_border
                            Column {
                                anchors.fill: parent
                                anchors.margins: 8
                                spacing: 2
                                Label {
                                    width: parent.width
                                    text: metricCard.modelData.label
                                    color: root.theme.readout_text_muted
                                    font.pointSize: parseFloat(root.theme.font_small)
                                    elide: Text.ElideRight
                                }
                                Label {
                                    width: parent.width
                                    text: metricCard.modelData.value
                                    color: root.theme.readout_text
                                    font.family: root.theme.font_mono
                                    font.pointSize: parseFloat(root.theme.font_small)
                                    font.bold: true
                                    elide: Text.ElideRight
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    RowLayout {
        Layout.fillWidth: true
        visible: root.result.frequencies.length > 0
        FrequencyStrip {
            Layout.fillWidth: true
            theme: root.theme
            frequencies: root.result.frequencies
            selectedIndex: frequencies.indexOf(root.result.current)
            onFrequencySelected: frequency => root.session.selectFrequency(frequency)
        }
        MeasurementButton {
            objectName: "measurementFollowLatest"
            theme: root.theme
            visible: root.result.browsing
            text: qsTr("跟随最新")
            onClicked: root.session.followLatest()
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
