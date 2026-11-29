pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 配置表单：与 Widgets 入口 ``test_configuration_page`` 同一版式。
//
// 版心 ``theme.contentWidth`` 居中、卡片（WizardGroup）竖排；每张卡片标题是主色浅底胶囊
// （QGroupBox::title 的样式），内部按“分组小标题 + 字段网格 + 预览说明”排布。
// 底部动作栏：上一步 / 保存配置 / 最终动作（主操作），与 build_action_bar 同序。
Rectangle {
    id: root
    required property var form
    required property var theme
    color: theme.canvas

    component Note: Label {
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontSmall
        textFormat: Text.PlainText
    }
    component Field: WizardField {
        required property string fieldKey
        theme: root.theme
        objectName: fieldKey
        Layout.fillWidth: true
        text: root.form.fields[fieldKey] ?? ""
        invalid: root.form.invalid[fieldKey] === true
        onEdited: value => root.form.edit(fieldKey, value)
    }
    component SelectField: ColumnLayout {
        id: choice
        required property string title
        required property string fieldKey
        Layout.fillWidth: true
        spacing: 4
        Label {
            text: choice.title
            color: root.theme.text_secondary
            font.pointSize: root.theme.fontSmall
        }
        ComboBox {
            Layout.fillWidth: true
            Accessible.name: choice.title
            model: root.form.choices[choice.fieldKey]
            currentIndex: root.form.state[choice.fieldKey]
            onActivated: index => root.form.choose(choice.fieldKey, index)
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 10
        spacing: 8

        Note { text: root.form.state.readOnly; visible: text.length > 0; color: root.theme.warning }
        Note { text: root.form.state.simulation; visible: text.length > 0 }
        ScrollView {
            id: scroller
            Layout.fillHeight: true
            Layout.fillWidth: true
            clip: true
            contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            ColumnLayout {
                width: Math.min(scroller.availableWidth, root.theme.contentWidth)
                x: (scroller.availableWidth - width) / 2
                spacing: 10

                WizardGroup {
                    theme: root.theme
                    title: qsTr("DUT 参数")
                    Layout.fillWidth: true
                    enabled: root.form.state.editable
                    ColumnLayout {
                        width: parent.width
                        spacing: 8
                        Label {
                            text: qsTr("DUT 频率扫描计划")
                            font.bold: true
                            font.pointSize: root.theme.fontSection
                            color: root.theme.text
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: width >= 630 ? 4 : 2
                            columnSpacing: 8
                            rowSpacing: 8
                            Field { label: qsTr("起始频率 (GHz)"); fieldKey: "freq_start" }
                            Field { label: qsTr("步长 (GHz)"); fieldKey: "freq_step" }
                            Field { label: qsTr("终止频率 (GHz)"); fieldKey: "freq_stop" }
                            Field { label: qsTr("增补 (GHz)"); fieldKey: "freq_extra"; placeholder: qsTr("例如 5.8, 6.2") }
                        }
                        Note { text: root.form.previews.frequency }
                        Note {
                            text: root.form.previews.frequencySummary
                            color: root.form.previews.frequencyWarning ? root.theme.warning
                                : root.theme.text_secondary
                            ToolTip.visible: frequencyTip.hovered
                            ToolTip.text: root.form.previews.frequencyDetail
                            HoverHandler { id: frequencyTip }
                        }
                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 10
                            Label {
                                text: qsTr("DUT 功率扫描计划")
                                font.bold: true
                                font.pointSize: root.theme.fontSection
                                color: root.theme.text
                            }
                            Item { Layout.fillWidth: true }
                            MeasurementButton {
                                theme: root.theme
                                text: qsTr("重建计划")
                                visible: root.form.previews.rebuild
                                onClicked: root.form.scanAction("rebuild", -1)
                            }
                            MeasurementButton {
                                objectName: "addScanPlan"
                                theme: root.theme
                                text: qsTr("+ 添加计划")
                                onClicked: root.form.scanAction("add", -1)
                            }
                        }
                        Repeater {
                            model: root.form.scanCount
                            delegate: ColumnLayout {
                                id: plan
                                required property int index
                                Layout.fillWidth: true
                                spacing: 4
                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 8
                                    Label {
                                        text: qsTr("计划 ") + (plan.index + 1)
                                        color: root.theme.text
                                        font.pointSize: root.theme.fontSmall
                                    }
                                    Field { label: qsTr("起始功率 (dBm)"); fieldKey: "scan_" + plan.index + "_start_power" }
                                    Field { label: qsTr("步长 (dB)"); fieldKey: "scan_" + plan.index + "_step" }
                                    Field { label: qsTr("终止功率 (dBm)"); fieldKey: "scan_" + plan.index + "_stop_power" }
                                    MeasurementButton {
                                        theme: root.theme
                                        text: qsTr("删除")
                                        enabled: root.form.scanCount > 1
                                        onClicked: root.form.scanAction("remove", plan.index)
                                    }
                                }
                                Note {
                                    text: root.form.previews.scan[plan.index] ?? ""
                                    color: root.form.previews.scanWarning[plan.index] ? root.theme.warning
                                        : root.theme.text_secondary
                                    ToolTip.visible: tips.hovered
                                    ToolTip.text: root.form.previews.scanTips[plan.index] ?? ""
                                    HoverHandler { id: tips }
                                }
                            }
                        }
                        Note {
                            text: root.form.previews.scanSummary
                            color: root.form.previews.summaryWarning ? root.theme.warning
                                : root.theme.text_secondary
                            ToolTip.visible: summaryTip.hovered
                            ToolTip.text: root.form.previews.scanDetail
                            HoverHandler { id: summaryTip }
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: width >= 550 ? 3 : 2
                            columnSpacing: 8
                            rowSpacing: 8
                            SelectField { title: qsTr("压缩点"); fieldKey: "compression" }
                            SelectField { title: qsTr("衰减器"); fieldKey: "attenuator" }
                            Field { label: qsTr("DUT 最大输入功率 (dBm)"); fieldKey: "max_input_power" }
                        }
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 12
                    WizardGroup {
                        theme: root.theme
                        Layout.fillWidth: true
                        Layout.preferredWidth: 3
                        title: qsTr("驱放参数")
                        visible: root.form.state.driver
                        enabled: root.form.state.editable
                        RowLayout {
                            width: parent.width
                            spacing: 8
                            Field { label: qsTr("驱动功放预估增益 (dB)"); fieldKey: "driver_gain" }
                            Field { label: qsTr("驱放最大输入功率 (dBm)"); fieldKey: "driver_max_input_power" }
                        }
                    }
                    WizardGroup {
                        theme: root.theme
                        Layout.fillWidth: true
                        Layout.preferredWidth: 2
                        title: qsTr("仪器连接")
                        Label {
                            width: parent.width
                            text: root.form.state.status
                            color: root.theme.text_secondary
                            wrapMode: Text.Wrap
                            font.pointSize: root.theme.fontSmall
                            textFormat: Text.PlainText
                        }
                    }
                }
            }
        }
        Note { text: root.form.state.error; visible: text.length > 0; color: root.theme.danger }
        // ---- 底部动作栏（与 build_action_bar 同序：上一步 / 保存 / 最终动作） ----------
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            MeasurementButton {
                objectName: "configurationBack"
                theme: root.theme
                text: qsTr("上一步")
                enabled: root.form.state.back
                onClicked: root.form.request("back")
            }
            MeasurementButton {
                objectName: "configurationSave"
                theme: root.theme
                text: qsTr("保存配置")
                enabled: root.form.state.editable
                onClicked: root.form.request("save")
            }
            MeasurementButton {
                objectName: "configurationFinalize"
                theme: root.theme
                text: root.form.state.finalizeText
                highlighted: true
                enabled: root.form.state.finalize
                ToolTip.visible: hovered
                ToolTip.text: root.form.state.finalizeTip
                visible: !root.form.state.connecting && !root.form.state.cleanupRequired
                    && !root.form.state.returnToMeasurement
                onClicked: root.form.request("finalize")
            }
            MeasurementButton {
                objectName: "configurationReturnToMeasurement"
                theme: root.theme
                text: qsTr("返回测量")
                highlighted: true
                visible: !!root.form.state.returnToMeasurement
                onClicked: root.form.request("returnToMeasurement")
            }
            MeasurementButton {
                objectName: "configurationRetryCleanup"
                theme: root.theme
                text: qsTr("重试清理")
                highlighted: true
                visible: root.form.state.cleanupRequired && !root.form.state.connecting
                onClicked: root.form.request("retryCleanup")
            }
            MeasurementButton {
                objectName: "configurationCancelConnection"
                theme: root.theme
                text: qsTr("取消连接")
                visible: root.form.state.connecting
                enabled: !root.form.state.cancelling
                onClicked: root.form.request("cancel")
            }
        }
    }
}
