pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    color: theme.canvas

    function cardRect(supply: string, destination: Item): rect {
        const index = form.supplies.indexOf(supply);
        const card = index < 0 ? null : supplyCards.itemAt(index);
        if (card) {
            const bounds = card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height));
            if (bounds.y < destination.height && bounds.y + bounds.height > 0)
                return bounds;
        }
        return Qt.rect(root.width / 2 - 66, root.height / 2 - 16, 132, 32);
    }

    component ChannelField: WizardField {
        required property var owner
        required property string fieldKey
        objectName: owner.supply + "_" + owner.name + "_" + fieldKey
        theme: root.theme
        Layout.fillWidth: true
        enabled: owner.active
        text: owner.settings?.[fieldKey] ?? ""
        invalid: owner.settings?.[fieldKey + "Invalid"] ?? false
        onEdited: value => root.form.edit(owner.supply, owner.name, fieldKey, value)
    }

    component Channel: Rectangle {
        id: channel
        required property string supply
        required property string name
        required property var settings
        required property bool bound
        readonly property bool active: settings?.enabled ?? false
        Layout.fillWidth: true
        implicitWidth: column.implicitWidth + 24
        implicitHeight: column.implicitHeight + 24
        radius: parseFloat(root.theme.radius_card)
        color: !active ? root.theme.disabled_bg
             : name === "CH1" ? root.theme.channel_warm : root.theme.channel_cool

        ColumnLayout {
            id: column
            anchors.fill: parent
            anchors.margins: 12
            RowLayout {
                Layout.fillWidth: true
                Label { text: channel.name; font.bold: true; color: root.theme.text }
                ComboBox {
                    objectName: channel.supply + "_" + channel.name + "_role"
                    Layout.fillWidth: true
                    enabled: channel.bound || channel.active
                    Accessible.name: channel.name + " 供电角色"
                    textRole: "label"
                    valueRole: "key"
                    model: {
                        const choices = [{label: "OFF", key: "off"}];
                        if ((channel.bound && root.form.state.driver) || channel.settings?.mode === "driver")
                            choices.push({label: "Driver", key: "driver"});
                        if (channel.bound || channel.settings?.mode === "dut")
                            choices.push({label: "DUT", key: "dut"});
                        return choices;
                    }
                    currentValue: channel.settings?.mode ?? "off"
                    onActivated: root.form.role(channel.supply, channel.name, currentValue)
                }
            }
            RowLayout {
                Layout.fillWidth: true
                ChannelField { owner: channel; fieldKey: "voltage"; label: "电压 (V)" }
                ChannelField { owner: channel; fieldKey: "current"; label: "电流 (A)" }
            }
            RowLayout {
                Layout.fillWidth: true
                CheckBox {
                    text: "过压保护"
                    enabled: channel.active
                    checked: channel.settings?.voltageProtection ?? false
                    onToggled: root.form.toggle(channel.supply, channel.name, "voltage", checked)
                }
                CheckBox {
                    text: "过流保护"
                    enabled: channel.active
                    checked: channel.settings?.currentProtection ?? false
                    onToggled: root.form.toggle(channel.supply, channel.name, "current", checked)
                }
            }
            RowLayout {
                Layout.fillWidth: true
                ColumnLayout {
                    Label { text: "上电顺序"; color: root.theme.text_secondary }
                    ComboBox {
                        objectName: channel.supply + "_" + channel.name + "_order"
                        Accessible.name: channel.name + " 上电顺序"
                        enabled: channel.active && count > 0
                        model: channel.settings?.orders ?? []
                        currentIndex: channel.settings?.order ?? -1
                        onActivated: index => root.form.order(channel.supply, channel.name, index)
                    }
                }
                ChannelField { owner: channel; fieldKey: "power_on_delay"; label: "上电间隔 (s)" }
            }
            CheckBox {
                objectName: channel.supply + "_" + channel.name + "_calibration"
                text: "Cal. 效率计算"
                enabled: channel.active
                checked: channel.settings?.calibration ?? false
                onToggled: root.form.toggle(channel.supply, channel.name, "calibration", checked)
            }
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 18
        spacing: 10
        Label {
            text: "电源配置"
            Layout.alignment: Qt.AlignHCenter
            font.pixelSize: 26
            font.bold: true
            color: root.theme.text
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.readOnly
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.warning
            textFormat: Text.PlainText
        }
        ScrollView {
            id: scroller
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            clip: true
            ColumnLayout {
                width: Math.min(root.theme.contentWidth, scroller.availableWidth)
                x: (scroller.availableWidth - width) / 2
                spacing: 10
                Label {
                    visible: root.form.supplies.length === 0
                    text: "当前没有绑定电源。"
                    color: root.theme.text_secondary
                }
                Repeater {
                    id: supplyCards
                    model: root.form.supplies
                    delegate: WizardGroup {
                        id: device
                        required property string modelData
                        readonly property var supplyData: root.form.devices[modelData]
                        Layout.fillWidth: true
                        theme: root.theme
                        title: (supplyData?.label ?? modelData) + "  ·  架位 " + (supplyData?.slot ?? "—")
                        enabled: root.form.state.editable
                        ColumnLayout {
                            width: parent.width
                            Label {
                                text: [device.supplyData?.model ?? "", device.supplyData?.address || "待绑定"].filter(Boolean).join("  ·  ")
                                color: device.supplyData?.bound ? root.theme.text_secondary : root.theme.warning
                                textFormat: Text.PlainText
                            }
                            GridLayout {
                                Layout.fillWidth: true
                                columns: width >= 560 ? 2 : 1
                                Channel {
                                    supply: device.modelData
                                    name: "CH1"
                                    settings: device.supplyData?.channels.CH1
                                    bound: device.supplyData?.bound ?? false
                                }
                                Channel {
                                    supply: device.modelData
                                    name: "CH2"
                                    settings: device.supplyData?.channels.CH2
                                    bound: device.supplyData?.bound ?? false
                                }
                            }
                        }
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.error
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.danger
            textFormat: Text.PlainText
        }
        RowLayout {
            Layout.fillWidth: true
            MeasurementButton {
                objectName: "powerBack"
                theme: root.theme
                text: root.form.state.backText ?? "上一步"
                visible: root.form.state.back
                enabled: root.form.state.navigable
                onClicked: root.form.request("back")
            }
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "powerNext"
                theme: root.theme
                text: "下一步"
                highlighted: true
                enabled: root.form.state.navigable
                onClicked: root.form.request("next")
            }
        }
    }
}
