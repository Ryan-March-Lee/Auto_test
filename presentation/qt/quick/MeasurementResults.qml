pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量结果：与 Widgets 入口的结果面同一内容顺序与配色。
//
// 结果面自上而下：线损监控台（四条通道的 Max/Min/Avg 深色玻璃格）→ 统计芯片行 →
// 深色读数条（当前频点大字 + 最新测量值芯片）→ 频点胶片条 + “跟随最新” → 曲线 →
// 结果表（等宽数字、右对齐）→ 摘要与来源。
//
// 深色读数条的底色、网格与内高光由 readout_surface.paint_readout_surface 自绘；这里用
// Canvas 复刻同一份画法（c8f0ff 网格 8% 透明度、顶部 20% 高光、1px readout_border）。
ColumnLayout {
    id: root
    required property var session
    required property var theme
    readonly property var result: session.result
    readonly property bool cableLoss: session.key === "cable_loss"
    //: 与 measurement_readout.MeasurementReadout.MINIMUM_HEIGHT 一致。
    readonly property int readoutHeight: 96
    readonly property int monitorHeight: 108
    spacing: 10

    // ---- 线损监控台：四格深色统计卡 ------------------------------------------
    RowLayout {
        Layout.fillWidth: true
        Layout.preferredHeight: root.monitorHeight
        visible: root.cableLoss && root.result.overview.length > 0
        spacing: 8

        Repeater {
            model: root.result.overview
            delegate: Rectangle {
                id: overviewCard
                required property var modelData
                Layout.fillWidth: true
                Layout.fillHeight: true
                radius: root.theme.radiusControl
                color: root.theme.readout_chip_bg
                border.width: 1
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
                            font.pointSize: root.theme.fontBody
                            font.weight: Font.Bold
                        }
                        Item { Layout.fillWidth: true }
                        Label {
                            text: qsTr("dB")
                            color: root.theme.readout_text_muted
                            font.pointSize: root.theme.fontSmall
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
                            {label: qsTr("Max"), value: overviewCard.modelData.maximum},
                            {label: qsTr("Min"), value: overviewCard.modelData.minimum},
                            {label: qsTr("Avg"), value: overviewCard.modelData.average}
                        ]
                        delegate: RowLayout {
                            required property var modelData
                            id: overviewMetric
                            Layout.fillWidth: true
                            Label {
                                text: overviewMetric.modelData.label
                                color: root.theme.readout_text_muted
                                font.pointSize: root.theme.fontSmall
                            }
                            Item { Layout.fillWidth: true }
                            Label {
                                text: overviewMetric.modelData.value
                                color: root.theme.readout_text
                                font.family: root.theme.font_mono
                                font.pointSize: root.theme.fontMonitorValue
                                font.weight: Font.DemiBold
                            }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }
            }
        }
    }

    // ---- 线损页的统计芯片行（非读数条场景） ------------------------------------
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
                font.pointSize: root.theme.fontSmall
                padding: 6
                background: Rectangle {
                    color: root.theme.surface_sunken
                    border.width: 1
                    border.color: root.theme.border
                    radius: root.theme.radiusControl
                }
            }
        }
    }

    // ---- 深色读数条：自绘底色与网格，文字芯片在上 ---------------------------------
    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: root.readoutHeight
        visible: !root.cableLoss
        radius: 8
        border.width: 1
        border.color: root.theme.readout_border
        gradient: Gradient {
            GradientStop { position: 0; color: root.theme.readout_body }
            GradientStop { position: 1; color: root.theme.readout_body_bottom }
        }
        //: readout_surface：22px 网格、8% 透明度、顶部 20% 高光。
        Canvas {
            anchors.fill: parent
            onPaint: {
                const ctx = getContext("2d");
                ctx.reset();
                const w = width, h = height;
                if (w <= 0 || h <= 0)
                    return;
                ctx.strokeStyle = Qt.rgba(1, 1, 1, 8 / 255);
                ctx.lineWidth = 1;
                for (let x = 0; x < w; x += 22) {
                    ctx.beginPath();
                    ctx.moveTo(x + 0.5, 0);
                    ctx.lineTo(x + 0.5, h);
                    ctx.stroke();
                }
                for (let y = 0; y < h; y += 22) {
                    ctx.beginPath();
                    ctx.moveTo(0, y + 0.5);
                    ctx.lineTo(w, y + 0.5);
                    ctx.stroke();
                }
                ctx.strokeStyle = Qt.rgba(1, 1, 1, 20 / 255);
                ctx.beginPath();
                ctx.moveTo(10.5, 1.5);
                ctx.lineTo(w - 10.5, 1.5);
                ctx.stroke();
            }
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
                    font.pointSize: root.theme.fontSmall
                    font.weight: Font.DemiBold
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
                        font.pointSize: root.theme.fontReadout
                        font.weight: Font.Bold
                    }
                    Label {
                        text: root.result.frequencies.length > 0 ? qsTr("GHz") : ""
                        color: root.theme.readout_text_muted
                        font.pointSize: root.theme.fontBody
                    }
                }
                Rectangle {
                    visible: root.result.active
                    Layout.alignment: Qt.AlignLeft
                    Layout.preferredWidth: 72
                    Layout.preferredHeight: 20
                    radius: 10
                    color: root.theme.readout_chip_bg
                    border.width: 1
                    border.color: root.theme.readout_accent
                    Label {
                        anchors.centerIn: parent
                        text: qsTr("测量中")
                        color: root.theme.readout_accent
                        font.pointSize: root.theme.fontSmall
                        font.weight: Font.DemiBold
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
                    font.pointSize: root.theme.fontSmall
                    font.weight: Font.DemiBold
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
                            radius: root.theme.radiusControl
                            color: root.theme.readout_chip_bg
                            border.width: 1
                            border.color: root.theme.readout_chip_border
                            Column {
                                anchors.fill: parent
                                anchors.margins: 8
                                spacing: 2
                                Label {
                                    width: parent.width
                                    text: metricCard.modelData.label
                                    color: root.theme.readout_text_muted
                                    font.pointSize: root.theme.fontSmall
                                    elide: Text.ElideRight
                                }
                                Label {
                                    width: parent.width
                                    text: metricCard.modelData.value
                                    color: root.theme.readout_text
                                    font.family: root.theme.font_mono
                                    font.pointSize: root.theme.fontSmall
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // ---- 频点胶片条 + 跟随最新 -----------------------------------------------
    RowLayout {
        Layout.fillWidth: true
        visible: root.result.frequencies.length > 0
        spacing: 8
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

    // ---- 结果表：等宽数字、右对齐、带表头与横向网格 ----------------------------
    RowLayout {
        Layout.fillWidth: true
        visible: root.result.rows.length > 0
        spacing: 0
        Repeater {
            model: root.result.columns
            delegate: Label {
                required property string modelData
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                text: modelData
                font.pointSize: root.theme.fontSmall
                font.weight: Font.DemiBold
                color: root.theme.header_text
                horizontalAlignment: Text.AlignRight
                topPadding: 6
                bottomPadding: 6
            }
        }
    }
    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 1
        visible: root.result.rows.length > 0
        color: root.theme.border
    }
    ListView {
        id: resultTable
        objectName: "measurementResultTable"
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(contentHeight, Math.max(0, Math.round(24 * 4.2)))
        visible: count > 0
        clip: true
        spacing: 0
        model: root.result.rows
        ScrollBar.vertical: ScrollBar { }
        delegate: Column {
            id: resultRow
            required property var modelData
            required property int index
            width: resultTable.width - (resultTable.contentHeight > resultTable.height ? 12 : 0)
            //: 交替行底色与 Widgets 的 measurementResultTable 一致。
            Rectangle {
                width: parent.width
                height: rowLayout.implicitHeight
                color: resultRow.index % 2 ? root.theme.surface_sunken : root.theme.surface
                RowLayout {
                    id: rowLayout
                    anchors.fill: parent
                    spacing: 0
                    Repeater {
                        model: resultRow.modelData
                        delegate: Label {
                            required property string modelData
                            Layout.fillWidth: true
                            Layout.preferredWidth: 1
                            text: modelData
                            color: root.theme.text
                            font.family: root.theme.font_mono
                            font.pointSize: root.theme.fontSmall
                            horizontalAlignment: Text.AlignRight
                            topPadding: 5
                            bottomPadding: 5
                        }
                    }
                }
            }
            Rectangle {
                width: parent.width
                height: 1
                color: root.theme.table_grid
            }
        }
    }
    Label {
        Layout.fillWidth: true
        text: root.result.summary
        visible: text.length > 0
        elide: Text.ElideRight
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontSmall
        padding: 6
        background: Rectangle {
            color: root.theme.surface_sunken
            border.width: 1
            border.color: root.theme.border
            radius: 10
        }
    }
    Label {
        Layout.fillWidth: true
        text: root.result.source
        textFormat: Text.PlainText
        visible: text.length > 0
        elide: Text.ElideMiddle
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontSmall
    }
}
