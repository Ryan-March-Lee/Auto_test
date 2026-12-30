pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量结果：与 Widgets 入口的结果面同一内容顺序与配色。
//
// 线损显示统计带、来源、曲线和摘要；驱动映射与功放显示读数条和可浏览频点的曲线。
// 独立窗口原有的详细数据通过标题栏入口按需展开。
ColumnLayout {
    id: root
    required property var session
    required property var theme
    required property bool motionEnabled
    property bool detailsVisible: false
    readonly property var result: session.result
    readonly property bool cableLoss: session.key === "cable_loss"
    readonly property bool resumeLoaded: session.resumeLoaded === true
    //: 与 measurement_readout.MeasurementReadout.MINIMUM_HEIGHT 一致。
    readonly property int readoutHeight: 96
    readonly property int monitorHeight: 108
    spacing: 10

    // ---- 线损监控台：四格深色统计卡 ------------------------------------------
    Rectangle {
        objectName: "cableLossMonitor"
        Layout.fillWidth: true
        Layout.fillHeight: false
        Layout.preferredHeight: Math.max(root.monitorHeight, overviewRow.implicitHeight + 20)
        implicitHeight: Layout.preferredHeight
        visible: root.cableLoss && root.result.overview.length > 0
        radius: 8
        color: root.theme.readout_body_bottom
        ReadoutGlass { anchors.fill: parent; theme: root.theme }

        RowLayout {
            id: overviewRow
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 14
            anchors.topMargin: 10
            anchors.bottomMargin: 10
            spacing: 8
            uniformCellSizes: true

            Repeater {
                model: root.result.overview
                delegate: Rectangle {
                    id: overviewCard
                    required property var modelData
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    implicitHeight: overviewText.implicitHeight + 16
                    radius: 8
                    color: root.theme.readout_chip_bg
                    border.width: 1
                    border.color: root.theme.readout_chip_border

                    ColumnLayout {
                        id: overviewText
                        anchors.fill: parent
                        anchors.leftMargin: 12
                        anchors.rightMargin: 12
                        anchors.topMargin: 8
                        anchors.bottomMargin: 8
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
                            Layout.topMargin: 4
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
                                id: overviewMetric
                                required property var modelData
                                Layout.fillWidth: true
                                Label {
                                    text: overviewMetric.modelData.label
                                    color: root.theme.readout_text_muted
                                    font.pointSize: root.theme.fontSmall
                                    font.weight: Font.DemiBold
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
    }

    Label {
        objectName: "measurementResultSource"
        Layout.fillWidth: true
        Layout.fillHeight: false
        text: root.result.source
        textFormat: Text.PlainText
        visible: root.cableLoss && text.length > 0
        elide: Text.ElideMiddle
        leftPadding: 2
        rightPadding: 2
        topPadding: 6
        bottomPadding: 6
        color: root.theme.text_muted
        font.pointSize: root.theme.fontSmall
    }

    // ---- 线损页的统计芯片行（非读数条场景） ------------------------------------
    Flow {
        Layout.fillWidth: true
        visible: root.detailsVisible && root.cableLoss && root.result.frequencies.length > 0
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

    // ---- 已加载未完成阶段任务的续测位置与操作摘要 ----------------------------
    Rectangle {
        objectName: "resumeLoadedBanner"
        Layout.fillWidth: true
        Layout.preferredHeight: resumeBannerColumn.implicitHeight + 14
        visible: root.resumeLoaded
        radius: root.theme.radiusCard
        color: root.theme.surface_sunken
        border.width: 1
        border.color: root.theme.primary_soft_border

        ColumnLayout {
            id: resumeBannerColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: 7
            spacing: 3
            readonly property var detail: root.session.resumeDetail || ({})
            readonly property string detailStageTaskId: detail && detail.stageTaskId ? String(detail.stageTaskId) : ""
            readonly property string sharedLoadedSid: {
                var rs = root.session ? root.session.resumeSession : null;
                return rs && rs.loadedStageTaskId ? String(rs.loadedStageTaskId) : "";
            }
            // 任务/尝试隔离键：任务切换、重载同任务（resumeLoadEpoch 递增）、清空加载、
            // 共享目标变化或面板可见性切换都会改变该键并显式复位全部 11 项确认。
            property string confirmationScopeKey: String(root.session ? root.session.resumeLoadEpoch : 0)
                + "|" + detailStageTaskId + "|" + sharedLoadedSid
                + "|" + (root.resumeLoaded ? "1" : "0") + "|vis:" + (root.visible ? "1" : "0")
            onConfirmationScopeKeyChanged: resetResumeConfirmations()

            Connections {
                target: root.session
                function onResumeConfirmationsReset() {
                    resumeBannerColumn.resetResumeConfirmations();
                }
            }
            Connections {
                target: root.session ? root.session.resumeSession : null
                function onConfirmationsReset() {
                    resumeBannerColumn.resetResumeConfirmations();
                }
            }

            function resetResumeConfirmations() {
                resumeConfirmInstrumentConnection.checked = false;
                resumeConfirmWiring.checked = false;
                resumeConfirmPower.checked = false;
                resumeConfirmConfiguration.checked = false;
                resumeConfirmCalibration.checked = false;
                resumeConfirmCommunication.checked = false;
                resumeConfirmProtectionCleared.checked = false;
                resumeConfirmDeviceActualSafety.checked = false;
                resumeConfirmDut.checked = false;
                resumeConfirmOriginalDataApplicable.checked = false;
                resumeConfirmPath2Wiring.checked = false;
            }

            function isConfirmationScopeCurrent() {
                return root.resumeLoaded === true
                    && detailStageTaskId.length > 0
                    && detailStageTaskId === sharedLoadedSid;
            }

            //: 汇总操作者在确认面板中真实勾选的确认项，绝不自动填充未勾选的确认值。
            //: 若展示目标与共享加载目标不一致（选择≠加载、跨页切换中或同步信号期间），先复位并以全 false 失败关闭。
            function resumeConfirmationMap() {
                if (!isConfirmationScopeCurrent()) {
                    resetResumeConfirmations();
                    return {
                        "instrument_connection_verified": false,
                        "wiring_confirmed": false,
                        "power_confirmed": false,
                        "configuration_confirmed": false,
                        "calibration_confirmed": false,
                        "communication_recovered": false,
                        "protection_cause_cleared": false,
                        "device_actual_safety_confirmed": false,
                        "dut_confirmed": false,
                        "original_data_applicable": false,
                        "path2_confirmed": false
                    };
                }
                return {
                    "instrument_connection_verified": resumeConfirmInstrumentConnection.checked,
                    "wiring_confirmed": resumeConfirmWiring.checked,
                    "power_confirmed": resumeConfirmPower.checked,
                    "configuration_confirmed": resumeConfirmConfiguration.checked,
                    "calibration_confirmed": resumeConfirmCalibration.checked,
                    "communication_recovered": resumeConfirmCommunication.checked,
                    "protection_cause_cleared": resumeConfirmProtectionCleared.checked,
                    "device_actual_safety_confirmed": resumeConfirmDeviceActualSafety.checked,
                    "dut_confirmed": resumeConfirmDut.checked,
                    "original_data_applicable": resumeConfirmOriginalDataApplicable.checked,
                    "path2_confirmed": resumeConfirmPath2Wiring.checked
                };
            }

            Label {
                objectName: "resumeLoadedBannerTitle"
                Layout.fillWidth: true
                text: (resumeBannerColumn.detail.progressText || "") + "  " + (resumeBannerColumn.detail.deliveryLabel || "")
                color: root.theme.text
                font.pointSize: root.theme.fontBody
                font.weight: Font.DemiBold
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedSavedPosition"
                Layout.fillWidth: true
                text: resumeBannerColumn.detail.savedPositionText || ""
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedNextPosition"
                Layout.fillWidth: true
                text: resumeBannerColumn.detail.nextPositionText || ""
                color: root.theme.primary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedInterruption"
                Layout.fillWidth: true
                text: resumeBannerColumn.detail.interruptionText || ""
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedPowerPoint"
                Layout.fillWidth: true
                text: (resumeBannerColumn.detail.pathAndFrequencyText || "") + "；" + (resumeBannerColumn.detail.powerPointText || "")
                color: root.theme.text_muted
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Flow {
                Layout.fillWidth: true
                spacing: 8
                MeasurementButton {
                    objectName: "resumeContinueFromBannerButton"
                    theme: root.theme
                    text: qsTr("继续测量")
                    highlighted: true
                    onClicked: root.session.continue_resume_measurement(resumeBannerColumn.resumeConfirmationMap())
                }
                MeasurementButton {
                    objectName: "resumeRestoreFrozenButton"
                    theme: root.theme
                    text: qsTr("恢复原配置继续")
                    onClicked: root.session.continue_resume_measurement(resumeBannerColumn.resumeConfirmationMap(), "restore_frozen")
                }
                MeasurementButton {
                    objectName: "resumeNewConfigTaskFromBannerButton"
                    theme: root.theme
                    text: qsTr("按新配置另建任务")
                    onClicked: root.session.continue_resume_measurement(resumeBannerColumn.resumeConfirmationMap(), "new_task")
                }
                MeasurementButton {
                    objectName: "resumeRestartFromBannerButton"
                    theme: root.theme
                    text: qsTr("重新开始")
                    onClicked: root.session.restart_loaded_resume_task()
                }
            }

            // 操作者现场安全确认输入：默认全部未勾选（失败关闭），只有经确认后才进入 S3.2 安全门。
            Label {
                objectName: "resumeConfirmationHint"
                Layout.fillWidth: true
                text: qsTr("续测安全确认（未勾全将被安全门拒绝并保留存档）：")
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            GridLayout {
                Layout.fillWidth: true
                columns: 3
                columnSpacing: 10
                rowSpacing: 2

                CheckBox {
                    id: resumeConfirmInstrumentConnection
                    objectName: "resumeConfirmInstrumentConnection"
                    property string confirmationField: "instrument_connection_verified"
                    text: qsTr("仪器连接已核实")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmWiring
                    objectName: "resumeConfirmWiring"
                    property string confirmationField: "wiring_confirmed"
                    text: qsTr("现场接线已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmPower
                    objectName: "resumeConfirmPower"
                    property string confirmationField: "power_confirmed"
                    text: qsTr("供电状态已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmConfiguration
                    objectName: "resumeConfirmConfiguration"
                    property string confirmationField: "configuration_confirmed"
                    text: qsTr("冻结配置已核对")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmCalibration
                    objectName: "resumeConfirmCalibration"
                    property string confirmationField: "calibration_confirmed"
                    text: qsTr("校准数据已核对")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmCommunication
                    objectName: "resumeConfirmCommunication"
                    property string confirmationField: "communication_recovered"
                    text: qsTr("仪器通信已恢复")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmProtectionCleared
                    objectName: "resumeConfirmProtectionCleared"
                    property string confirmationField: "protection_cause_cleared"
                    text: qsTr("保护原因已排除")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmDeviceActualSafety
                    objectName: "resumeConfirmDeviceActualSafety"
                    property string confirmationField: "device_actual_safety_confirmed"
                    text: qsTr("设备实际安全状态确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmDut
                    objectName: "resumeConfirmDut"
                    property string confirmationField: "dut_confirmed"
                    text: qsTr("被测件状态已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmOriginalDataApplicable
                    objectName: "resumeConfirmOriginalDataApplicable"
                    property string confirmationField: "original_data_applicable"
                    text: qsTr("原测数据仍适用")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: resumeConfirmPath2Wiring
                    objectName: "resumeConfirmPath2Wiring"
                    property string confirmationField: "path2_confirmed"
                    text: qsTr("路径 2 接线已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
            }
            Label {
                objectName: "resumeConfirmationStatusLabel"
                Layout.fillWidth: true
                visible: text.length > 0
                text: root.session.resumeStatusMessage || ""
                color: root.session.resumeLastError.length > 0 ? root.theme.danger : root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
        }
    }

    // ---- 深色读数条：自绘底色与网格，文字芯片在上 ---------------------------------
    Rectangle {
        objectName: "measurementReadout"
        Layout.fillWidth: true
        Layout.fillHeight: false
        Layout.preferredHeight: Math.max(root.readoutHeight + (root.result.active ? 3 : 0),
                                         readoutIdentity.implicitHeight + 20)
        visible: !root.cableLoss
        radius: 8
        color: root.theme.readout_body_bottom
        ReadoutGlass { anchors.fill: parent; theme: root.theme }

        RowLayout {
            id: readoutContent
            objectName: "measurementReadoutContent"
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 14
            anchors.topMargin: 10
            anchors.bottomMargin: 10
            spacing: 14
            ColumnLayout {
                id: readoutIdentity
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
                            ? String(root.result.current) + (Number.isInteger(root.result.current) ? ".0" : "") : "—"
                        color: root.theme.readout_text
                        font.family: root.theme.font_mono
                        font.pointSize: root.theme.fontReadout
                        font.weight: Font.Bold
                    }
                    Label {
                        Layout.alignment: Qt.AlignBottom
                        text: root.result.frequencies.length > 0 ? qsTr("GHz") : ""
                        color: root.theme.readout_text_muted
                        font.pointSize: root.theme.fontBody
                    }
                }
                Rectangle {
                    visible: root.result.active
                    Layout.alignment: Qt.AlignLeft
                    Layout.topMargin: 2
                    Layout.preferredWidth: liveLabel.implicitWidth + 30
                    Layout.preferredHeight: liveLabel.implicitHeight + 4
                    radius: 10
                    color: root.theme.readout_chip_bg
                    border.width: 1
                    border.color: root.theme.readout_accent
                    Rectangle {
                        id: livePulse
                        anchors.left: parent.left
                        anchors.leftMargin: 7
                        anchors.verticalCenter: parent.verticalCenter
                        width: 10
                        height: width
                        radius: width / 2
                        color: root.theme.readout_accent
                        opacity: 0.2
                        SequentialAnimation on opacity {
                            running: root.motionEnabled && root.result.active && root.visible
                            loops: Animation.Infinite
                            onStopped: livePulse.opacity = 0.2
                            NumberAnimation { from: 0.2; to: 0.55; duration: root.theme.motionBreathMs / 2; easing.type: Easing.InOutSine }
                            NumberAnimation { from: 0.55; to: 0.2; duration: root.theme.motionBreathMs / 2; easing.type: Easing.InOutSine }
                        }
                    }
                    Rectangle {
                        x: livePulse.x + 3
                        anchors.verticalCenter: parent.verticalCenter
                        width: 4; height: 4; radius: 2
                        color: root.theme.readout_accent
                    }
                    Label {
                        id: liveLabel
                        x: 22
                        anchors.verticalCenter: parent.verticalCenter
                        text: qsTr("测量中")
                        color: root.theme.readout_accent
                        font.pointSize: root.theme.fontSmall
                        font.weight: Font.DemiBold
                    }
                }
                Item { Layout.fillHeight: true }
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
                RowLayout {
                    Layout.fillWidth: true
                    uniformCellSizes: true
                    spacing: 5
                    Repeater {
                        model: root.result.metrics
                        delegate: Rectangle {
                            id: metricCard
                            required property var modelData
                            objectName: "measurementMetric" + modelData.label
                            property string text: modelData.label + "  " + modelData.value + " " + modelData.unit
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            implicitHeight: chipText.implicitHeight + 8
                            radius: 8
                            color: root.theme.readout_chip_bg
                            border.width: 1
                            border.color: root.theme.readout_chip_border
                            Column {
                                id: chipText
                                anchors.fill: parent
                                anchors.leftMargin: 8
                                anchors.rightMargin: 8
                                anchors.topMargin: 4
                                anchors.bottomMargin: 4
                                Label {
                                    width: parent.width
                                    text: metricCard.modelData.label
                                    color: root.theme.readout_text_muted
                                    font.pointSize: root.theme.fontSmall
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }
                                Row {
                                    width: parent.width
                                    spacing: 2
                                    Label {
                                        text: metricCard.modelData.value
                                        color: root.theme.readout_text
                                        font.family: root.theme.font_mono
                                        font.pointSize: 11
                                        font.weight: Font.DemiBold
                                    }
                                    Label {
                                        anchors.bottom: parent.bottom
                                        text: metricCard.modelData.unit
                                        color: root.theme.readout_text_muted
                                        font.pointSize: root.theme.fontSmall
                                    }
                                }
                            }
                        }
                    }
                }
                Item { Layout.fillHeight: true }
            }
        }
        NumberAnimation {
            id: readoutFade
            objectName: "measurementReadoutFade"
            target: readoutContent
            property: "opacity"
            from: 0.55
            to: 1
            duration: root.theme.motionDataMs
            easing.type: Easing.OutCubic
        }
        Connections {
            target: root.cableLoss ? null : root.session
            function onFrequencyBrowsed() {
                if (root.motionEnabled && root.visible && !readoutFade.running)
                    readoutFade.start();
            }
        }
        Connections {
            target: root
            function onMotionEnabledChanged() {
                if (!root.motionEnabled) {
                    readoutFade.stop();
                    readoutContent.opacity = 1;
                }
            }
        }
    }

    // ---- 频点胶片条 + 跟随最新 -----------------------------------------------
    RowLayout {
        Layout.fillWidth: true
        visible: root.detailsVisible && root.cableLoss && root.result.frequencies.length > 0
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
        objectName: "measurementPlot"
        Layout.fillWidth: true
        Layout.fillHeight: true
        Layout.preferredHeight: 1
        frequencyNavigation: !root.cableLoss
        zoomControls: false
        traceInteraction: !root.cableLoss
        plot: root.session.plot
        adapter: root.session.plot.adapter
        theme: root.theme
    }

    // ---- 结果表：等宽数字、右对齐、带表头与横向网格 ----------------------------
    RowLayout {
        Layout.fillWidth: true
        visible: (root.detailsVisible || root.resumeLoaded) && root.result.rows.length > 0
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
        visible: (root.detailsVisible || root.resumeLoaded) && root.result.rows.length > 0
        color: root.theme.border
    }
    ListView {
        id: resultTable
        objectName: "measurementResultTable"
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(contentHeight, Math.max(0, Math.round(24 * 4.2)))
        visible: (root.detailsVisible || root.resumeLoaded) && count > 0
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
        objectName: "measurementResultSummary"
        Layout.fillWidth: true
        Layout.fillHeight: false
        text: root.result.summary
        visible: (root.cableLoss || root.resumeLoaded) && text.length > 0
        wrapMode: Text.Wrap
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontSmall
        leftPadding: 10
        rightPadding: 10
        topPadding: 7
        bottomPadding: 7
        background: Rectangle {
            color: root.theme.surface_sunken
            border.width: 1
            border.color: root.theme.border
            radius: 10
        }
    }
}
