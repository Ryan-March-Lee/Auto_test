pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 配置表单：与旧 Widgets 测试配置页逐项同版式（旧页已在 PG-05 H10 退役）。
//
// 版心 ``theme.contentWidth``（1180）在页面里居中，内容列宽再减 4px（Widgets 的
// ``QGridLayout`` 右边距）：DUT 卡片整行占满，驱放参数与仪器连接按 3:2 并排在下一行。
// DUT 组内每一行都是“编号 + 标签 + 输入框”的横向排布，位置与 1280×820 的 Widgets
// 页面量测一致（编号列 70、标签取字体自然宽、输入框 140、行距 8）。
// 底部动作栏固定在页面底部：左侧是保存提示，右侧依次是上一步 / 保存配置 / 最终动作。
Rectangle {
    id: root
    objectName: "testConfigurationForm"
    required property var form
    required property var theme
    color: theme.canvas

    //: 行标签（9.5pt 正文色，与输入框同高、垂直居中）。
    component RowLabel: Label {
        height: 32
        verticalAlignment: Text.AlignVCenter
        font.pointSize: root.theme.fontBody
        color: root.theme.text
    }
    //: 计划编号：12pt 半粗（QLabel[role=fieldLabel]），行高与输入框一致。
    component PlanNumber: Label {
        width: 70
        height: 32
        verticalAlignment: Text.AlignVCenter
        font.pointSize: root.theme.fontField
        font.weight: Font.DemiBold
        color: root.theme.text
    }
    //: 区块标题：10.5pt 半粗（QLabel[role=section]），一行高 18。
    component SectionTitle: Label {
        font.pointSize: root.theme.fontSection
        font.weight: Font.DemiBold
        color: root.theme.text
    }
    //: 预览说明：9.5pt 次级色（QLabel[role=note] + tone muted），一行高 17。
    component Note: Label {
        Layout.fillWidth: true
        Layout.preferredHeight: Math.max(17, implicitHeight)
        wrapMode: Text.Wrap
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontBody
        textFormat: Text.PlainText
    }

    readonly property real contentWidth: root.theme.contentWidth
    //: 版心宽度按滚动区视口收窄（Widgets 的 ``QScrollArea.setWidgetResizable`` 同做法）：
    //: 窗口比 1180 窄时内容列跟着变窄，底栏与按钮才不会被推到窗口外。
    readonly property real viewportWidth: scroller.availableWidth > 0
        ? scroller.availableWidth : width
    readonly property real columnWidth: Math.max(0,
        Math.min(root.viewportWidth, root.contentWidth) - 4)
    //: 滚动内容用视口居中，底栏用整页居中。
    readonly property real columnInset: Math.max(0,
        (root.viewportWidth - root.columnWidth) / 2)
    readonly property real contentInset: Math.max(0,
        (root.viewportWidth - root.contentWidth) / 2)
    readonly property real barInset: Math.max(0,
        (width - root.contentWidth) / 2)
    readonly property real instrumentWidth: Math.round(root.columnWidth * 466 / 1176)
    readonly property real driverWidth: root.columnWidth - 12 - root.instrumentWidth

    ColumnLayout {
        anchors.fill: parent
        anchors.topMargin: 4
        spacing: 10

        Note {
            objectName: "testConfigurationReadOnlyNotice"
            Layout.leftMargin: root.columnInset
            Layout.rightMargin: root.columnInset
            //: 混合宿主已带“当前配置只读：”前缀，独立会话只给原因；统一成同一句可见文案。
            readonly property string readOnlyReason:
                root.form.state.readOnly.replace("当前配置只读：", "")
            text: readOnlyReason.length > 0
                ? qsTr("当前配置只读：") + readOnlyReason : ""
            visible: text.length > 0
            color: root.theme.warning
        }
        Note {
            objectName: "testConfigurationSimulationNotice"
            Layout.leftMargin: root.columnInset
            Layout.rightMargin: root.columnInset
            text: root.form.state.simulation
            visible: text.length > 0
        }

        ScrollView {
            id: scroller
            objectName: "testConfigurationScrollView"
            Layout.fillHeight: true
            Layout.fillWidth: true
            clip: true
            contentWidth: availableWidth
            contentHeight: formContent.implicitHeight
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            ColumnLayout {
                id: formContent
                width: root.columnWidth
                x: root.contentInset
                spacing: 12

                WizardGroup {
                    objectName: "testConfigurationDutGroup"
                    theme: root.theme
                    title: qsTr("DUT 参数")
                    Layout.fillWidth: true
                    implicitWidth: root.columnWidth
                    enabled: root.form.state.editable

                    ColumnLayout {
                        //: 卡片内容按卡片宽度铺满（``parent`` 是 ``WizardGroup`` 的内容列）。
                        width: parent.width
                        spacing: 8

                        SectionTitle { objectName: "frequencySweepTitle"; text: qsTr("DUT频率扫描计划") }

                        //: 行内字段横向排布（编号 + 标签 + 输入框），与 1280×820 下 Widgets
                        //: 的量测一致；窗口窄到放不下整行时按 ``Flow`` 折到下一行，而不是
                        //: 把输入框和按钮推到滚动区外面（Widgets 的 ``QGridLayout`` 也是换行
                        //: 而不是溢出）。外面裹一层 ``Item``：``Flow`` 的隐式宽度是“全部
                        //: 排成一行”的宽度，直接当布局项会让整张卡片撑到那个宽度。
                        Item {
                            Layout.fillWidth: true
                            Layout.preferredHeight: frequencyRow.implicitHeight
                            Flow {
                                id: frequencyRow
                                width: parent.width
                                spacing: 6
                                PlanNumber { objectName: "frequencyPlanNumber"; text: qsTr("计划 1") }
                                RowLabel { text: root.form.labels.freq_start }
                                InlineField {
                                    fieldKey: "freq_start"
                                    labelVisible: false
                                    theme: root.theme
                                    text: root.form.fields.freq_start ?? ""
                                    invalid: root.form.invalid.freq_start === true
                                    onEdited: value => root.form.edit("freq_start", value)
                                }
                                Item { width: 6; height: 1 }
                                RowLabel { text: root.form.labels.freq_step }
                                InlineField {
                                    fieldKey: "freq_step"
                                    labelVisible: false
                                    theme: root.theme
                                    text: root.form.fields.freq_step ?? ""
                                    invalid: root.form.invalid.freq_step === true
                                    onEdited: value => root.form.edit("freq_step", value)
                                }
                                Item { width: 6; height: 1 }
                                RowLabel { text: root.form.labels.freq_stop }
                                InlineField {
                                    fieldKey: "freq_stop"
                                    labelVisible: false
                                    theme: root.theme
                                    text: root.form.fields.freq_stop ?? ""
                                    invalid: root.form.invalid.freq_stop === true
                                    onEdited: value => root.form.edit("freq_stop", value)
                                }
                                Item { width: 6; height: 1 }
                                RowLabel { text: root.form.labels.freq_extra }
                                InlineField {
                                    fieldKey: "freq_extra"
                                    labelVisible: false
                                    theme: root.theme
                                    text: root.form.fields.freq_extra ?? ""
                                    placeholder: qsTr("例如 5.8, 6.2（可留空）")
                                    invalid: root.form.invalid.freq_extra === true
                                    onEdited: value => root.form.edit("freq_extra", value)
                                }
                            }
                        }
                        Note {
                            objectName: "frequencyPreview"
                            text: root.form.previews.frequency
                            ToolTip.visible: frequencyTip.hovered
                            ToolTip.text: root.form.previews.frequencyDetail
                            HoverHandler { id: frequencyTip }
                        }
                        Note {
                            objectName: "frequencySummary"
                            text: root.form.previews.frequencySummary
                            color: root.form.previews.frequencyWarning ? root.theme.warning
                                : root.theme.text_secondary
                        }

                        Item {
                            id: powerHeader
                            objectName: "scanHeader"
                            Layout.fillWidth: true
                            Layout.preferredHeight: 32
                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                text: qsTr("DUT功率扫描计划")
                                color: root.theme.text
                                font.pointSize: root.theme.fontSection
                                font.weight: Font.DemiBold
                            }
                            MeasurementButton {
                                id: rebuild
                                objectName: "rebuildScanPlan"
                                anchors.right: parent.right
                                anchors.rightMargin: addButton.visible
                                    ? addButton.width + 8 : 0
                                theme: root.theme
                                text: qsTr("重建计划")
                                visible: root.form.previews.rebuild
                                onClicked: root.form.scanAction("rebuild", -1)
                            }
                            MeasurementButton {
                                id: addButton
                                objectName: "addScanPlan"
                                anchors.right: parent.right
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
                                Item {
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: planRow.implicitHeight
                                    Flow {
                                        id: planRow
                                        width: parent.width
                                        spacing: 6
                                        PlanNumber { objectName: "scanPlanNumber_" + plan.index; text: qsTr("计划 ") + (plan.index + 1) }
                                        RowLabel { text: root.form.labels.start_power }
                                        InlineField {
                                            fieldKey: "scan_" + plan.index + "_start_power"
                                            labelVisible: false
                                            theme: root.theme
                                            text: root.form.fields["scan_" + plan.index + "_start_power"] ?? ""
                                            invalid: root.form.invalid["scan_" + plan.index + "_start_power"] === true
                                            onEdited: value => root.form.edit("scan_" + plan.index + "_start_power", value)
                                        }
                                        Item { width: 6; height: 1 }
                                        RowLabel { text: root.form.labels.step }
                                        InlineField {
                                            fieldKey: "scan_" + plan.index + "_step"
                                            labelVisible: false
                                            theme: root.theme
                                            text: root.form.fields["scan_" + plan.index + "_step"] ?? ""
                                            invalid: root.form.invalid["scan_" + plan.index + "_step"] === true
                                            onEdited: value => root.form.edit("scan_" + plan.index + "_step", value)
                                        }
                                        Item { width: 6; height: 1 }
                                        RowLabel { text: root.form.labels.stop_power }
                                        InlineField {
                                            fieldKey: "scan_" + plan.index + "_stop_power"
                                            labelVisible: false
                                            theme: root.theme
                                            text: root.form.fields["scan_" + plan.index + "_stop_power"] ?? ""
                                            invalid: root.form.invalid["scan_" + plan.index + "_stop_power"] === true
                                            onEdited: value => root.form.edit("scan_" + plan.index + "_stop_power", value)
                                        }
                                        MeasurementButton {
                                            objectName: "scanDelete_" + plan.index
                                            theme: root.theme
                                            ghost: true
                                            text: qsTr("删除")
                                            enabled: root.form.scanCount > 1
                                            onClicked: root.form.scanAction("remove", plan.index)
                                        }
                                    }
                                }
                                Note {
                                    objectName: "scanPreview_" + plan.index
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
                            objectName: "scanSummary"
                            text: root.form.previews.scanSummary
                            color: root.form.previews.summaryWarning ? root.theme.warning
                                : root.theme.text_secondary
                            ToolTip.visible: summaryTip.hovered
                            ToolTip.text: root.form.previews.scanDetail
                            HoverHandler { id: summaryTip }
                        }

                        GridLayout {
                            objectName: "dutGrid"
                            Layout.fillWidth: true
                            columns: 4
                            columnSpacing: 10
                            rowSpacing: 8
                            RowLabel {
                                text: qsTr("压缩点")
                                Layout.preferredWidth: 145
                            }
                            ConfigComboBox {
                                theme: root.theme
                                objectName: "compressionCombo"
                                Layout.preferredWidth: 140
                                Layout.preferredHeight: 32
                                model: root.form.choices.compression
                                currentIndex: root.form.state.compression ?? 0
                                onActivated: index => root.form.choose("compression", index)
                            }
                            RowLabel {
                                text: qsTr("衰减器")
                                Layout.preferredWidth: 118
                            }
                            ConfigComboBox {
                                theme: root.theme
                                objectName: "attenuatorCombo"
                                Layout.fillWidth: true
                                Layout.preferredHeight: 32
                                model: root.form.choices.attenuator
                                currentIndex: root.form.state.attenuator ?? 0
                                onActivated: index => root.form.choose("attenuator", index)
                            }
                            RowLabel {
                                text: root.form.labels.max_input_power
                                Layout.preferredWidth: 145
                            }
                            InlineField {
                                fieldKey: "max_input_power"
                                labelVisible: false
                                theme: root.theme
                                text: root.form.fields.max_input_power ?? ""
                                invalid: root.form.invalid.max_input_power === true
                                onEdited: value => root.form.edit("max_input_power", value)
                            }
                            Item { Layout.preferredWidth: 118 }
                            Item { Layout.fillWidth: true }
                        }
                    }
                }

                RowLayout {
                    Layout.fillWidth: true
                    Layout.preferredHeight: -1
                    spacing: 12
                    //: 驱放列即使隐藏也保留宽度：Widgets 的 3:2 网格列宽不随可见性变化，
                    //: “仪器连接”因此始终贴右（x=762），不会在无驱放时滑到左边。
                    Item {
                        Layout.preferredWidth: root.driverWidth
                        Layout.preferredHeight: driverCard.visible
                            ? driverCard.implicitHeight : 0
                        WizardGroup {
                            id: driverCard
                            objectName: "testConfigurationDriverGroup"
                            width: parent.width
                            theme: root.theme
                            title: qsTr("驱放参数")
                            visible: root.form.state.driver
                            enabled: root.form.state.editable
                            ColumnLayout {
                                width: parent.width
                                spacing: 8
                                Row {
                                    spacing: 6
                                    RowLabel { text: root.form.labels.driver_gain }
                                    InlineField {
                                        fieldKey: "driver_gain"
                                        labelVisible: false
                                        theme: root.theme
                                        text: root.form.fields.driver_gain ?? ""
                                        placeholder: qsTr("例如 30.0（启用驱动时填写）")
                                        onEdited: value => root.form.edit("driver_gain", value)
                                    }
                                }
                                Row {
                                    spacing: 6
                                    RowLabel { text: root.form.labels.driver_max_input_power }
                                    InlineField {
                                        fieldKey: "driver_max_input_power"
                                        labelVisible: false
                                        theme: root.theme
                                        text: root.form.fields.driver_max_input_power ?? ""
                                        placeholder: qsTr("例如 0.0（启用驱动时必填）")
                                        onEdited: value => root.form.edit("driver_max_input_power", value)
                                    }
                                }
                            }
                        }
                    }
                    WizardGroup {
                        objectName: "testConfigurationInstrumentGroup"
                        theme: root.theme
                        Layout.preferredWidth: root.instrumentWidth
                        implicitHeight: 84
                        title: qsTr("仪器连接")
                        ColumnLayout {
                            width: parent.width
                            spacing: 8
                            Label {
                                objectName: "runStatusLabel"
                                Layout.fillWidth: true
                                text: root.form.state.status
                                color: root.theme.text_secondary
                                wrapMode: Text.Wrap
                                font.pointSize: root.theme.fontBody
                                textFormat: Text.PlainText
                            }
                        }
                    }
                }
            }
        }

        Note {
            objectName: "testConfigurationErrorNote"
            Layout.leftMargin: root.columnInset
            Layout.rightMargin: root.columnInset
            text: root.form.state.error
            visible: text.length > 0
            color: root.theme.danger
        }

        // ---- 底部动作栏（与 Widgets 的 build_action_bar 同序） --------------------
        Rectangle {
            objectName: "configurationActionBar"
            Layout.fillWidth: true
            Layout.leftMargin: root.barInset
            Layout.rightMargin: root.barInset
            Layout.preferredHeight: 45
            radius: root.theme.radiusSoft
            border.width: 1
            border.color: root.theme.border
            gradient: Gradient {
                GradientStop { position: 0; color: root.theme.surface }
                GradientStop { position: 1; color: root.theme.surface_tint }
            }
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                anchors.leftMargin: 1
                anchors.rightMargin: 1
                anchors.bottomMargin: 1
                height: 2
                radius: root.theme.radiusSoft - 1
                color: root.theme.card_shadow
            }
            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 15
                anchors.rightMargin: 19
                anchors.topMargin: 10
                anchors.bottomMargin: 2
                spacing: 10
                Label {
                    objectName: "configurationSaveHint"
                    Layout.fillWidth: true
                    Layout.alignment: Qt.AlignVCenter
                    text: qsTr("修改参数后请保存配置，运行时使用已保存并冻结的配置。")
                    color: root.theme.text_secondary
                    font.pointSize: root.theme.fontSmall
                    elide: Text.ElideRight
                    textFormat: Text.PlainText
                }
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
                    ghost: true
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
                    ToolTip.visible: hovered && root.form.state.finalizeTip.length > 0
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
                    objectName: "configurationRecoverConnection"
                    theme: root.theme
                    text: qsTr("恢复连接并清理")
                    highlighted: true
                    visible: root.form.state.cleanupRequired
                    enabled: !root.form.state.connecting
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("使用当前运行的冻结配置重新连接仪器，确认 RF 与电源安全关闭；不会恢复测量")
                    onClicked: root.form.request("recoverConnection")
                }
                MeasurementButton {
                    objectName: "configurationRetryCleanup"
                    theme: root.theme
                    text: qsTr("重试清理")
                    ghost: true
                    visible: root.form.state.cleanupRequired
                    enabled: !root.form.state.connecting
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("仪器通信仍正常时，重新执行安全清理")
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
}
